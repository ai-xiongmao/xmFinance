"""启动后端 API（只读查询 + 任务控制面）。

用法::

    .venv\\Scripts\\python.exe run.py
    .venv\\Scripts\\python.exe run.py --port 9000

三进程架构下，这个进程**不负责采集**：采集由 ``python -m data serve`` 独立运行，
两者只通过 ``var/`` 里的数据库与状态文件交汇。

环境变量：``FIN_TDX_DIR``（兼容 ``TDX_DIR``）/ ``FIN_HOST`` / ``FIN_PORT`` /
``FIN_RELOAD`` / ``FIN_CORS`` / ``FIN_STATIC_DIR``。
"""

from __future__ import annotations

import argparse

import uvicorn

from api.app import create_app
from data.core.config import Settings

settings = Settings.from_env()
app = create_app(settings)


def main() -> None:
    parser = argparse.ArgumentParser(description="本地量化数据服务")
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    parser.add_argument("--reload", action="store_true", default=settings.reload)
    args = parser.parse_args()

    uvicorn.run(
        "run:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()
