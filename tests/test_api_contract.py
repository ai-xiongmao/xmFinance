"""后端契约测试：路由只认 ``api.deps``，与真实数据源解耦。

这里用假的 ``TdxClient`` 覆盖依赖，跑通全部端点——证明「后端层不关心数据从
哪里来」，也保证重构期间接口形状不再漂移。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from api.deps import get_client
from data.core.config import Settings, SyncConfig
from data.store import Store


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "datetime": datetime(2026, 11, 25),
                "open": 10.0,
                "high": 11.0,
                "low": 9.5,
                "close": 10.8,
                "amount": 1.2e7,
                "volume": 1_200_000,
            },
            {
                "datetime": datetime(2026, 11, 26),
                "open": 10.8,
                "high": 11.2,
                "low": 10.6,
                "close": 11.0,
                "amount": 9.8e6,
                "volume": 900_000,
            },
        ]
    )


class FakeTdxClient:
    """只实现路由真正调用的 9 个方法，签名与真实客户端一致。"""

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "tdx": {"root": "fake", "readonly": True},
            "markets": {"sh": {"securities": 2, "day_files": 2}},
            "latest_trade_day": "2026-11-26",
            "gbbq": {"events": 0},
            "blocks": 1,
        }

    def securities(self, **kwargs: Any) -> tuple[list[dict], int]:
        rows = [
            {
                "symbol": "sh600000", "code": "600000", "market": "sh", "name": "浦发银行",
                "pinyin": "PFYH", "type": "stock", "type_label": "股票",
                "has_day": True, "has_min1": False, "has_min5": False,
            }
        ]
        return rows, 1

    def security(self, symbol: str, market: str | None = None) -> dict:
        return {
            "symbol": "sh600000", "code": "600000", "market": "sh", "name": "浦发银行",
            "pinyin": "PFYH", "type": "stock", "type_label": "股票",
            "has_day": True, "day_records": 2, "first_day": "2026-11-25", "last_day": "2026-11-26",
        }

    def kline(self, symbol: str, **kwargs: Any) -> tuple[pd.DataFrame, dict]:
        meta = {
            "symbol": "sh600000", "code": "600000", "market": "sh",
            "freq": kwargs.get("freq", "day"), "adjust": kwargs.get("adjust", "none"),
            "count": 2, "start": "2026-11-25", "end": "2026-11-26",
        }
        return _frame(), meta

    def minute_bars(self, symbol: str, **kwargs: Any) -> tuple[pd.DataFrame, dict]:
        meta = {
            "symbol": "sh600000", "code": "600000", "market": "sh",
            "freq": str(kwargs.get("freq", 1)), "count": 2,
            "start": "2026-11-26 09:30", "end": "2026-11-26 09:31",
        }
        return _frame(), meta

    def snapshot(self, **kwargs: Any) -> list[dict]:
        return [
            {
                "symbol": "sh600000", "code": "600000", "market": "sh", "name": "浦发银行",
                "type": "stock", "type_label": "股票",
                "datetime": datetime(2026, 11, 26),
                "open": 10.8, "high": 11.2, "low": 10.6, "close": 11.0,
                "amount": 9.8e6, "volume": 900_000, "prev_close": 10.8,
                "change": 0.2, "change_pct": 1.85,
            }
        ]

    def blocks(self, **kwargs: Any) -> list[dict]:
        return [
            {"name": "银行", "source": "custom", "file": "bk1.blk", "count": 1, "header": "银行"}
        ]

    def block_members(self, name: str, **kwargs: Any) -> tuple[dict, list[dict]]:
        info = {"name": name, "source": "custom", "file": "bk1.blk", "count": 1, "header": name}
        members = [{"symbol": "sh600000", "code": "600000", "market": "sh", "name": "浦发银行"}]
        return info, members

    def xdxr(self, symbol: str, market: str | None = None) -> list[dict]:
        return [
            {
                "date": "2026-07-15", "dividend": 0.32, "songzhuan": 0.0,
                "peigu": 0.0, "peigujia": 0.0, "dividend_per_10": 3.2,
            }
        ]


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    config = SyncConfig(root=tmp_path)
    config.save()
    store = Store(config.db_path, parquet_root=tmp_path / "parquet", backend="parquet")
    store.upsert_symbol(
        {
            "symbol": "sh600000", "code": "600000", "market": "sh",
            "sec_type": "stock", "name": "浦发银行", "list_date": "1999-11-10",
        }
    )
    store.upsert_bars([
        ("sh600000", "2026-11-25", 10.0, 11.0, 9.5, 10.8, 1_200_000, 1.2e7, None, None, "股", "test", "2026-11-26"),
        ("sh600000", "2026-11-26", 10.8, 11.2, 10.6, 11.0, 900_000, 9.8e6, None, None, "股", "test", "2026-11-26"),
    ])
    store.update_symbol(
        "sh600000", daily_start="2026-11-25", daily_end="2026-11-26",
        loaded_bars=2, remaining_days=0, is_completed=1, status="done", volume_unit="股",
    )

    settings = Settings(root=tmp_path, tdx_dir=str(tmp_path / "no-tdx"))
    app = create_app(settings)
    app.state.ak_root = tmp_path
    # 关键：把数据源换成假的，路由本身不需要任何改动
    app.dependency_overrides[get_client] = lambda: FakeTdxClient()

    with TestClient(app) as test_client:
        yield test_client


# 15 个端点的最小可访问集合
ENDPOINTS = [
    "/api/health",
    "/api/securities",
    "/api/securities/sh600000",
    "/api/kline/sh600000",
    "/api/minute/sh600000",
    "/api/snapshot",
    "/api/blocks",
    "/api/blocks/%E9%93%B6%E8%A1%8C",
    "/api/xdxr/sh600000",
    "/api/ak/overview",
    "/api/ak/symbols",
    "/api/ak/bars/sh600000",
    "/api/ak/runs",
    "/api/ak/task",
    "/api",
]


def test_all_endpoints_reachable_with_fake_client(client: TestClient) -> None:
    for path in ENDPOINTS:
        response = client.get(path)
        assert response.status_code == 200, f"{path} -> {response.status_code}: {response.text[:200]}"


def test_kline_shape_is_stable(client: TestClient) -> None:
    data = client.get("/api/kline/sh600000").json()
    assert data["meta"]["count"] == 2
    assert data["bars"][0]["close"] == pytest.approx(10.8)
    assert set(data["bars"][0]) == {"datetime", "open", "high", "low", "close", "amount", "volume"}


def test_snapshot_computes_trade_day(client: TestClient) -> None:
    data = client.get("/api/snapshot", params={"only_latest": True}).json()
    assert data["count"] == 1
    assert data["trade_day"] == "2026-11-26"


def test_ak_bars_uses_store_not_sqlite(client: TestClient) -> None:
    """日线从 Parquet 读——证明后端只依赖存储门面。"""
    data = client.get("/api/ak/bars/sh600000", params={"limit": 5}).json()
    assert data["count"] == 2
    assert data["bars"][-1]["trade_date"] == "2026-11-26"
    assert data["bars"][-1]["close"] == pytest.approx(11.0)
    assert data["meta"]["progress"] == 1.0


def test_missing_tdx_returns_503_not_500(tmp_path: Path) -> None:
    """通达信目录不存在时，健康检查报 503 且带原因，而不是 500。"""
    config = SyncConfig(root=tmp_path)
    config.save()
    app = create_app(Settings(root=tmp_path, tdx_dir=str(tmp_path / "no-tdx")))
    app.state.ak_root = tmp_path
    with TestClient(app) as test_client:
        response = test_client.get("/api/health")
    assert response.status_code == 503
    assert "通达信数据不可用" in response.json()["detail"]


def test_openapi_freezes_route_contract(client: TestClient) -> None:
    """OpenAPI 是前端的唯一事实来源，路径集合变化必须显式改这里。"""
    paths = set(client.get("/openapi.json").json()["paths"])
    assert paths == {
        "/api/health",
        "/api/securities",
        "/api/securities/{symbol}",
        "/api/kline/{symbol}",
        "/api/minute/{symbol}",
        "/api/snapshot",
        "/api/blocks",
        "/api/blocks/{name}",
        "/api/xdxr/{symbol}",
        "/api/ak/overview",
        "/api/ak/symbols",
        "/api/ak/bars/{symbol}",
        "/api/ak/runs",
        "/api/ak/health",
        "/api/ak/indicators",
        "/api/ak/task",
        "/api/ak/task/run",
        "/api/ak/task/stop",
    }
