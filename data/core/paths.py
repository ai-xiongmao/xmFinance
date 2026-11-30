"""项目路径解析（唯一出口）。

任何模块都不得自己拼 ``Path(__file__).parent``，一律从这里取。
阶段 1 保留对旧目录 ``akshare_data/`` 的探测，等 ``var/`` 数据迁移完成后删除。
"""

from __future__ import annotations

import os
from pathlib import Path

# data/core/paths.py -> data/core -> data -> <项目根>
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# ---- 代码侧 ----
WEB_DIR = PROJECT_ROOT / "web"
WEB_DIST = WEB_DIR / "dist"
DOCS_DIR = PROJECT_ROOT / "docs"

# ---- 运行期数据（gitignore，与代码彻底分离）----
VAR_DIR = PROJECT_ROOT / "var"

# ---- 过渡：旧数据目录 ----
LEGACY_DATA_DIR = PROJECT_ROOT / "akshare_data"


def _has_db(root: Path) -> bool:
    return (root / "db" / "akshare.sqlite").is_file()


def resolve_data_root(explicit: str | Path | None = None) -> Path:
    """决定运行期数据根目录。

    优先级：显式参数 > ``FIN_DATA_ROOT`` > ``VAR_DIR``（已有库时）> 旧目录 > ``VAR_DIR``。
    这样在数据搬迁前也能直接跑起来。
    """
    if explicit:
        return Path(explicit)

    env = os.environ.get("FIN_DATA_ROOT")
    if env:
        return Path(env)

    if _has_db(VAR_DIR):
        return VAR_DIR
    if _has_db(LEGACY_DATA_DIR):
        return LEGACY_DATA_DIR
    return VAR_DIR


def default_tdx_dir() -> str:
    return os.environ.get("FIN_TDX_DIR") or os.environ.get("TDX_DIR") or r"D:\Software\tongdaxin"
