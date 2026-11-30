"""pytest 公共夹具。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from data.tdx import TdxClient
from data.tdx.config import DEFAULT_TDX_DIR

TDX_DIR = Path(os.environ.get("TDX_DIR", DEFAULT_TDX_DIR))


def tdx_available() -> bool:
    return (TDX_DIR / "vipdoc").is_dir()


requires_tdx = pytest.mark.skipif(
    not tdx_available(), reason=f"未找到通达信数据目录: {TDX_DIR}"
)


@pytest.fixture(scope="session")
def client() -> TdxClient:
    if not tdx_available():
        pytest.skip(f"未找到通达信数据目录: {TDX_DIR}")
    return TdxClient(tdx_dir=TDX_DIR, use_cache=False)
