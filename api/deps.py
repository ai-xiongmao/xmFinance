"""后端依赖注入（唯一出口）。

路由函数只声明 ``XxxDep``，不直接读 ``app.state``、不自己拼路径、不自己开 SQLite。
这样测试可以用 ``app.dependency_overrides[get_client] = lambda: FakeClient()``
把整条数据链路换掉，不需要真实通达信目录，也不需要联网。

依赖方向：

    routers/  ──▶  deps.py  ──▶  data.tdx / data.store / data.core.config
                                   （只依赖公开接口，不 import 内部实现）
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from data.core.config import Settings, SyncConfig
from data.store import Store
from data.tdx.client import TdxClient


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_client(request: Request) -> TdxClient:
    """通达信只读客户端。目录不可用时返回 503 而不是 500。"""
    client = getattr(request.app.state, "client", None)
    if client is None:
        detail = getattr(request.app.state, "error", None) or "数据客户端未初始化"
        raise HTTPException(status_code=503, detail=f"通达信数据不可用: {detail}")
    return client


def get_config(request: Request) -> SyncConfig:
    """同步任务配置。测试可用 ``app.state.ak_root`` 指向临时目录。"""
    root = getattr(request.app.state, "ak_root", None)
    return SyncConfig.load(root)


def get_store(request: Request, config: SyncConfig = Depends(get_config)) -> Store:
    """存储门面（按配置选 Parquet / SQLite 后端）。

    同一个 app 内按 db_path 缓存，避免每个请求都执行一次建表语句；
    配置被 Web 控制台改写后 db_path 通常不变，因此缓存一直有效。
    """
    cached: Store | None = getattr(request.app.state, "store", None)
    if cached is None or str(cached.db_path) != str(config.db_path):
        cached = Store.from_config(config)
        request.app.state.store = cached
    return cached


def get_bar_catalog(request: Request) -> Any:
    """兼容旧命名：``/api/tdx`` 与 ``/api/ak`` 共享同一个存储门面。"""
    return get_store(request, get_config(request))


SettingsDep = Annotated[Settings, Depends(get_settings)]
ClientDep = Annotated[TdxClient, Depends(get_client)]
ConfigDep = Annotated[SyncConfig, Depends(get_config)]
StoreDep = Annotated[Store, Depends(get_store)]
