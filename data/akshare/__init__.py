"""AKShare 采集适配器：限速、接口探测、倒序游标同步、Cron 调度。"""

from __future__ import annotations

from data.akshare.ratelimit import RateLimiter
from data.akshare.sources import AkshareSource
from data.akshare.syncer import RunReport, Syncer

__all__ = ["RateLimiter", "AkshareSource", "Syncer", "RunReport"]
