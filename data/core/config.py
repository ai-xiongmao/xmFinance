"""统一配置入口（合并了重构前的通达信设置与同步配置）。

三个层共用这一份配置：

* 原数据层：``interval`` / ``cooldown`` / ``cron`` / ``enabled`` / ``seed_*``
* 后端层：``host`` / ``port`` / ``cors_origins`` / ``static_dir``
* 存储层：``storage`` / ``root``（派生 ``db_path`` 与 ``parquet_dir``）

优先级：环境变量 > ``<root>/config.json`` > 代码默认值。
环境变量前缀统一 ``FIN_``，同时兼容旧名 ``TDX_*`` / ``AKDATA_*`` 一个版本周期。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from data.core.paths import default_tdx_dir, resolve_data_root

# 首批示例标的：上证指数 / 上证 A 股指数
DEFAULT_SEED_INDICES = ["sh000001", "sh000002"]

_TRUE = {"1", "true", "yes", "on"}


def _env_bool(*names: str, default: bool = False) -> bool:
    for name in names:
        raw = os.environ.get(name)
        if raw is not None:
            return raw.strip().lower() in _TRUE
    return default


def _env_str(*names: str, default: str | None = None) -> str | None:
    for name in names:
        raw = os.environ.get(name)
        if raw:
            return raw
    return default


@dataclass(slots=True)
class Settings:
    """全项目唯一配置对象。"""

    # ---- 路径 ----
    # 运行期数据根：db/ parquet/ state/ logs/ 都在它下面
    root: Path = field(default_factory=resolve_data_root)
    tdx_dir: str = field(default_factory=default_tdx_dir)
    cache_dir: str | None = None

    # ---- 后端 ----
    host: str = "127.0.0.1"
    port: int = 8000
    reload: bool = False
    cors_origins: list[str] = field(default_factory=lambda: ["*"])
    # 前端产物目录；None 表示后端不托管静态文件（纯三进程模式）
    static_dir: str | None = None

    # ---- 存储 ----
    # parquet: 元数据 SQLite + 日线 Parquet 分片（S3）
    # sqlite : 全部落单库（兼容旧行为，用于回滚）
    storage: str = "parquet"

    # ---- 同步限速 ----
    interval: float = 1.0          # 两次请求最小间隔（秒），跨进程生效
    cooldown: float = 300.0        # 命中限流后的冷却时间（秒）

    # ---- 同步策略 ----
    chunk_days: int = 0            # 每轮每只票最多向前补多少交易日；0 = 补到上市日
    max_symbols_per_run: int = 500
    max_retries: int = 3
    retry_backoff: float = 5.0

    # ---- 时点 ----
    close_hour: int = 15
    close_minute: int = 30
    timezone: str = "Asia/Shanghai"

    # ---- 定时任务 ----
    cron: str = "35 15 * * 1-5"
    # 置 False 后调度进程下一轮直接跳过，不需要杀进程
    enabled: bool = True

    # ---- 首批标的 ----
    seed_indices: list[str] = field(default_factory=lambda: list(DEFAULT_SEED_INDICES))
    seed_stocks: bool = False

    # ---- 输出 ----
    export_csv: bool = False

    # ------------------------------------------------------------------ #
    # 派生路径
    # ------------------------------------------------------------------ #
    @property
    def db_path(self) -> Path:
        return Path(self.root) / "db" / "akshare.sqlite"

    @property
    def parquet_dir(self) -> Path:
        return Path(self.root) / "parquet"

    @property
    def daily_dir(self) -> Path:
        return Path(self.root) / "daily"

    @property
    def log_dir(self) -> Path:
        return Path(self.root) / "logs"

    @property
    def state_dir(self) -> Path:
        return Path(self.root) / "state"

    @property
    def config_file(self) -> Path:
        return Path(self.root) / "config.json"

    def ensure_dirs(self) -> None:
        for path in (
            Path(self.root),
            self.db_path.parent,
            self.parquet_dir,
            self.daily_dir,
            self.log_dir,
            self.state_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    # 加载 / 保存
    # ------------------------------------------------------------------ #
    @classmethod
    def from_env(cls) -> "Settings":
        """只读环境变量构造（不读 config.json），给 uvicorn 用。"""
        cors = _env_str("FIN_CORS", "TDX_CORS", default="*") or "*"
        return cls(
            root=resolve_data_root(),
            tdx_dir=default_tdx_dir(),
            cache_dir=_env_str("FIN_CACHE_DIR", "TDX_CACHE_DIR"),
            host=_env_str("FIN_HOST", "TDX_HOST", default="127.0.0.1") or "127.0.0.1",
            port=int(_env_str("FIN_PORT", "TDX_PORT", default="8000") or "8000"),
            reload=_env_bool("FIN_RELOAD", "TDX_RELOAD"),
            cors_origins=[item.strip() for item in cors.split(",") if item.strip()] or ["*"],
            static_dir=_env_str("FIN_STATIC_DIR"),
        )

    @classmethod
    def load(cls, root: str | Path | None = None) -> "Settings":
        """环境变量 + config.json 共同决定（数据层与调度器用）。"""
        base = resolve_data_root(root) if root else resolve_data_root()
        config = cls(root=base)

        file = Path(base) / "config.json"
        if file.is_file():
            payload = json.loads(file.read_text(encoding="utf-8"))
            for key, value in payload.items():
                if hasattr(config, key):
                    setattr(config, key, value)
            config.root = Path(base)

        # 环境变量覆盖（新名优先，兼容旧名）
        env_map: list[tuple[tuple[str, ...], str, object]] = [
            (("FIN_INTERVAL", "AKDATA_INTERVAL"), "interval", float),
            (("FIN_CHUNK_DAYS", "AKDATA_CHUNK_DAYS"), "chunk_days", int),
            (("FIN_CRON", "AKDATA_CRON"), "cron", str),
            (("FIN_MAX_SYMBOLS", "AKDATA_MAX_SYMBOLS"), "max_symbols_per_run", int),
            (("FIN_TDX_DIR", "TDX_DIR"), "tdx_dir", str),
            (("FIN_STORAGE",), "storage", str),
        ]
        for names, attr, cast in env_map:
            raw = _env_str(*names)
            if raw:
                setattr(config, attr, cast(raw))

        seed_stocks = _env_str("FIN_SEED_STOCKS", "AKDATA_SEED_STOCKS")
        if seed_stocks is not None:
            config.seed_stocks = seed_stocks.strip().lower() in _TRUE
        enabled = _env_str("FIN_ENABLED")
        if enabled is not None:
            config.enabled = enabled.strip().lower() in _TRUE

        config.root = Path(config.root)
        return config

    def save(self) -> None:
        """只写运行期可改项（Web 控制台改 cron/开关/限速时调用）。"""
        self.ensure_dirs()
        payload = asdict(self)
        payload["root"] = str(self.root)
        self.config_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )


# 兼容旧名：data/akshare 与 data/store 仍在用 SyncConfig
SyncConfig = Settings
