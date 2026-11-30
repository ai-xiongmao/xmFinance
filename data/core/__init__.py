"""公共基础设施：配置、路径、契约模型。"""

from __future__ import annotations

from data.core.config import Settings, SyncConfig
from data.core.paths import PROJECT_ROOT, VAR_DIR, WEB_DIR, resolve_data_root

__all__ = [
    "Settings",
    "SyncConfig",
    "PROJECT_ROOT",
    "VAR_DIR",
    "WEB_DIR",
    "resolve_data_root",
]
