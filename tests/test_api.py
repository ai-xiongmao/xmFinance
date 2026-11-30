"""HTTP 接口测试。"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from data.core.config import Settings
from tests.conftest import requires_tdx

pytestmark = requires_tdx


@pytest.fixture(scope="module")
def api() -> TestClient:
    app = create_app(Settings())
    with TestClient(app) as http:
        yield http


def test_health(api: TestClient) -> None:
    response = api.get("/api/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["tdx"]["readonly_enforced"] is True
    assert set(payload["markets"]) == {"sh", "sz", "bj"}


def test_securities(api: TestClient) -> None:
    response = api.get("/api/securities", params={"keyword": "600000", "limit": 5})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] >= 1
    assert len(payload["items"]) <= 5
    assert payload["items"][0]["symbol"].startswith(("sh", "sz", "bj"))


def test_security_detail(api: TestClient) -> None:
    response = api.get("/api/securities/sh600000")
    assert response.status_code == 200
    assert response.json()["name"] == "浦发银行"


def test_kline(api: TestClient) -> None:
    response = api.get("/api/kline/600000", params={"limit": 5})
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 5
    assert len(payload["bars"]) == 5
    assert payload["bars"][0]["datetime"] < payload["bars"][-1]["datetime"]


def test_kline_qfq(api: TestClient) -> None:
    response = api.get("/api/kline/600000", params={"adjust": "qfq", "limit": 3})
    assert response.status_code == 200
    assert response.json()["meta"]["adjust"] == "qfq"


def test_kline_bad_freq(api: TestClient) -> None:
    response = api.get("/api/kline/600000", params={"freq": "hour"})
    assert response.status_code == 422


def test_kline_missing(api: TestClient) -> None:
    response = api.get("/api/kline/sz009999")
    assert response.status_code == 404


def test_minute(api: TestClient) -> None:
    response = api.get("/api/minute/600000", params={"freq": 5, "limit": 3})
    assert response.status_code == 200
    assert response.json()["meta"]["freq"] == "5min"


def test_blocks(api: TestClient) -> None:
    response = api.get("/api/blocks", params={"source": "custom"})
    assert response.status_code == 200
    assert response.json()["total"] >= 1


def test_block_detail(api: TestClient) -> None:
    response = api.get("/api/blocks/融资融券")
    assert response.status_code == 200
    payload = response.json()
    assert payload["block"]["count"] > 100
    assert payload["members"]


def test_xdxr(api: TestClient) -> None:
    response = api.get("/api/xdxr/600000")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] > 10
    assert "dividend" in payload["items"][0]


def test_snapshot(api: TestClient) -> None:
    response = api.get("/api/snapshot", params={"market": "bj", "limit": 3})
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 3
    assert payload["items"][0]["close"] > 0


def test_ui_page(api: TestClient) -> None:
    """前端页面与其静态资源可访问。"""
    page = api.get("/ui/")
    assert page.status_code == 200
    # 三个页签：通达信 / AKShare / 同步任务
    assert "本地行情中枢" in page.text
    assert "AKShare 数据" in page.text
    assert "同步任务" in page.text

    # 构建产物是带哈希的静态资源，从页面里把真实文件名抓出来再验证可访问
    assets = re.findall(r'(?:src|href)="\./(assets/[^"]+)"', page.text)
    assert assets, "index.html 未引用构建产物，可能未执行 npm run build"
    for rel in assets:
        assert api.get(f"/ui/{rel}").status_code == 200, rel

    root = api.get("/", follow_redirects=False)
    assert root.status_code in (302, 307)
    assert root.headers["location"] == "/ui/"
