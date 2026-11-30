"""原数据层：从通达信本地文件与 AKShare 网络接口取数，规范化后写入本地存储。

本层不含任何 HTTP 服务，可独立跑批：

    python -m data sync          # 增量同步
    python -m data backfill      # 回填历史
    python -m data serve         # 常驻，按 cron 触发

子包：

* :mod:`data.tdx`      —— 通达信离线文件只读适配器
* :mod:`data.akshare`  —— AKShare 采集、限速、同步引擎
* :mod:`data.store`    —— 统一存储（元数据 SQLite + 日线 Parquet 分片）
* :mod:`data.core`     —— 配置、路径、契约模型
"""

from __future__ import annotations

__version__ = "0.2.0"
