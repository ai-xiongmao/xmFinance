"""FastAPI 应用装配。

这里是**唯一**知道「有哪些路由」的地方：路由本身不 import 彼此，数据访问全部
经过 :mod:`api.deps`，因此可以用 ``app.dependency_overrides`` 整体替换数据源。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from api.routers.ak import router as ak_router
from api.routers.task import router as task_router
from api.routers.tdx import router as tdx_router
from data import __version__
from data.core.config import Settings
from data.core.paths import WEB_DIST
from data.tdx.client import TdxClient
from data.tdx.exceptions import TdxError

logger = logging.getLogger("api")


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动时建立客户端并预热证券主表（失败不阻塞启动，交由接口返回 503）。"""
    settings: Settings = app.state.settings
    app.state.store = None
    try:
        client = TdxClient(tdx_dir=settings.tdx_dir, cache_dir=settings.cache_dir)
        app.state.client = client
        app.state.error = None
        # 预热：证券主表与板块清单（只读扫描，约百毫秒级）
        client.master.frame()
        client.block_reader.blocks()
        logger.info("通达信数据目录已就绪: %s", client.paths.root)
    except TdxError as exc:
        app.state.client = None
        app.state.error = str(exc)
        logger.error("通达信数据目录初始化失败: %s", exc)
    yield
    app.state.client = None
    app.state.store = None


def create_app(settings: Settings | None = None) -> FastAPI:
    """创建 FastAPI 应用。"""
    settings = settings or Settings.from_env()

    app = FastAPI(
        title="本地量化数据服务",
        description=(
            "两个数据域：\n"
            "- `/api` 通达信离线数据（日/周/月/分钟线、证券主表、板块、除权除息与复权）\n"
            "- `/api/ak` AKShare 同步数据与定时任务控制面\n\n"
            "通达信安装目录只读，永不写入。"
        ),
        version=__version__,
        lifespan=_lifespan,
    )
    app.state.settings = settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(tdx_router, prefix="/api", tags=["tdx"])
    app.include_router(ak_router, prefix="/api/ak", tags=["akshare"])
    app.include_router(task_router, prefix="/api/ak", tags=["task"])

    # 前端产物托管是**可选项**：
    #   1. FIN_STATIC_DIR 显式指定（前后端分离部署）
    #   2. web/dist 已构建则自动挂载
    #   3. 都没有就不挂 —— 开发态用 `npm run dev`（5173）直连本服务
    static_root = settings.static_dir or (str(WEB_DIST) if WEB_DIST.is_dir() else None)
    if static_root:
        app.mount("/ui", StaticFiles(directory=static_root, html=True), name="ui")

    @app.middleware("http")
    async def _cache_headers(request, call_next):
        """静态资源分两种缓存策略，否则「改了前端但页面还是旧的」。

        * ``/ui/assets/*``：文件名带内容 hash，内容变了文件名必变，可以永久缓存。
        * ``/ui/`` 与 ``index.html``：**必须每次回源验证**。它引用的 hash 文件名
          会随每次构建变，旧文件同时被删；一旦 HTML 被浏览器缓存住，加载到的
          就是一个 404 的 JS，页面结构还在但所有点击都没反应。
        """
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/ui"):
            if path.startswith("/ui/assets/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/", include_in_schema=False)
    def index() -> RedirectResponse:  # pragma: no cover - 便捷跳转
        return RedirectResponse(url="/ui/" if static_root else "/docs")

    @app.get("/api", include_in_schema=False)
    def api_index() -> dict[str, object]:  # pragma: no cover - 便捷入口
        return {
            "name": "finance",
            "version": __version__,
            "docs": "/docs",
            "endpoints": sorted(
                {route.path for route in app.routes if getattr(route, "path", "").startswith("/api")}
            ),
        }

    return app
