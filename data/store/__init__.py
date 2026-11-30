"""统一存储层门面。

对外只有 :class:`Store` 一个入口，内部由两部分组成：

* :class:`data.store.sqlite.MetaStore` —— 交易日历、同步信息表、运行日志（事务 / 唯一约束）
* :class:`data.store.parquet.ParquetBarStore` —— 日线明细（按 symbol/year 分片）

``Store`` 的方法签名与原「全部落 SQLite」的版本完全一致，因此采集层与 API 层
不需要知道自己用的是哪种后端。``backend="sqlite"`` 可一键回退到旧行为。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from data.store.parquet import COLUMNS, ParquetBarStore
from data.store.sqlite import (
    STATUS_DONE,
    STATUS_ERROR,
    STATUS_NO_DATA,
    STATUS_PENDING,
    STATUS_SYNCING,
    MetaStore,
    now_iso,
)

__all__ = [
    "Store",
    "MetaStore",
    "ParquetBarStore",
    "COLUMNS",
    "STATUS_PENDING",
    "STATUS_SYNCING",
    "STATUS_DONE",
    "STATUS_ERROR",
    "STATUS_NO_DATA",
    "now_iso",
]

_DEFAULT_BACKEND = "parquet"

# SQLite 后端的概览缓存：1781 万行做一次 COUNT + COUNT(DISTINCT) 约 2 秒，
# 而页面 15 秒轮询一次。落盘缓存 + 后台刷新，请求永远不等这次聚合。
# TTL 取 5 分钟：重算只要 2 秒，没必要像 Parquet 那样拖到 30 分钟。
_STATS_FILE = "bar_stats.json"
_STATS_TTL = 300.0


class Store:
    """存储门面：元数据走 SQLite，日线走 Parquet 分片或 SQLite 单表。"""

    def __init__(
        self,
        db_path: str | Path,
        parquet_root: str | Path | None = None,
        backend: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.backend = (backend or os.environ.get("FIN_STORAGE") or _DEFAULT_BACKEND).lower()
        # db_path = <root>/db/akshare.sqlite → parquet 默认落在 <root>/parquet
        self.parquet_root = (
            Path(parquet_root) if parquet_root else self.db_path.parent.parent / "parquet"
        )
        self.meta = MetaStore(self.db_path)
        self.bars_store = ParquetBarStore(self.parquet_root)
        self._stats_path = self.db_path.parent.parent / "state" / _STATS_FILE
        self._stats_lock = threading.Lock()
        self._stats_busy = False

    @classmethod
    def from_config(cls, config: Any) -> "Store":
        """按配置建 Store——**唯一**推荐的构造方式。

        直接写 ``Store(config.db_path)`` 会落到默认后端：配置文件改成 ``sqlite`` 后
        同步进程仍往 Parquet 写，页面读 SQLite，两边悄悄分叉。所有进程（API、调度、
        CLI）都必须经过这里，保证「配置说哪个后端，全线就是哪个后端」。
        """
        return cls(
            config.db_path,
            parquet_root=config.parquet_dir,
            backend=config.storage,
        )

    # ------------------------------------------------------------------ #
    # 日线：按后端分派
    # ------------------------------------------------------------------ #
    def upsert_bars(self, rows: Sequence[Sequence[Any]]) -> int:
        if self.backend == "sqlite":
            return self.meta.sqlite_upsert_bars(rows)
        return self.bars_store.upsert_bars(rows)

    def bars(
        self,
        symbol: str,
        start: str | None = None,
        end: str | None = None,
        limit: int | None = None,
    ):
        if self.backend == "sqlite":
            return self.meta.sqlite_bars(symbol, start=start, end=end, limit=limit)
        return self.bars_store.bars(symbol, start=start, end=end, limit=limit)

    def bar_range(self, symbol: str) -> tuple[str | None, str | None, int]:
        if self.backend == "sqlite":
            return self.meta.sqlite_bar_range(symbol)
        return self.bars_store.bar_range(symbol)

    def cross_section(
        self, trade_date: str, columns: Sequence[str] = ("symbol", "close", "volume", "amount")
    ):
        """某一天的全市场横截面——选股／回测每天要做一次的那个查询。

        SQLite 后端走覆盖索引，实测 11ms；Parquet 后端要摊开全部分片，约 40 秒。
        """
        if self.backend == "sqlite":
            return self.meta.sqlite_cross_section(trade_date, columns)
        return self.bars_store.cross_section(trade_date, columns)

    def bar_stats(self, max_age: float | None = None) -> dict[str, Any]:
        """日线概览（与后端无关）：行数、标的数、起止日期、分片与体积。

        两种后端都要全库聚合，都不适合放在请求里：
        * Parquet：7.9 万个文件约 40 秒 → ``cached_stats()``；
        * SQLite：1781 万行 COUNT 约 2 秒 → 落盘 ``state/bar_stats.json``。

        两者都是「读旧值 + 后台重算」，页面刷新永远不等聚合。``max_age<=0`` 强制重算。
        """
        if self.backend == "sqlite":
            return self._sqlite_bar_stats(_STATS_TTL if max_age is None else max_age)
        return self.bars_store.cached_stats()

    def _sqlite_bar_stats(self, max_age: float) -> dict[str, Any]:
        payload = self._read_stats()
        if payload is not None and max_age > 0:
            if time.time() - float(payload.get("at") or 0) > max_age:
                self._refresh_stats_async()
            return self._stats_view(payload)
        return self._stats_view(self._compute_sqlite_stats())

    def _compute_sqlite_stats(self) -> dict[str, Any]:
        # COUNT(DISTINCT symbol) 要扫 1781 万条主键索引，实测 56 秒，绝不能放在这里；
        # 「有日线的标的数」直接取元数据表，8ms，且与页面展示的口径一致。
        conn = self.meta.reader()
        row = conn.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_bar"
        ).fetchone()
        symbols = conn.execute(
            "SELECT COUNT(*) FROM stock_sync WHERE loaded_bars > 0"
        ).fetchone()[0]
        if not symbols and row[0]:
            # 只有日线、没有元数据的退化场景（例如手工灌库）才走精确统计：
            # 它要扫 1781 万条主键索引，56 秒一次，不能当常规路径。
            symbols = conn.execute("SELECT COUNT(DISTINCT symbol) FROM daily_bar").fetchone()[0]
        payload = {
            "at": time.time(),
            "rows": int(row[0] or 0),
            "start": row[1],
            "end": row[2],
            "symbols": int(symbols or 0),
        }
        self._write_stats(payload)
        return payload

    def _stats_view(self, payload: dict[str, Any]) -> dict[str, Any]:
        # 体积取实时文件大小（一次 stat，纳秒级），其余走缓存
        size = self.db_path.stat().st_size if self.db_path.is_file() else 0
        return {
            "partitions": 0,
            "symbols": int(payload.get("symbols") or 0),
            "rows": int(payload.get("rows") or 0),
            "start": payload.get("start"),
            "end": payload.get("end"),
            "bytes": size,
            "cached_at": payload.get("at"),
        }

    def _read_stats(self) -> dict[str, Any] | None:
        try:
            payload = json.loads(self._stats_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _write_stats(self, payload: dict[str, Any]) -> None:
        try:
            self._stats_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._stats_path.with_name(_STATS_FILE + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._stats_path)  # 原子替换，读端不会读到半个文件
        except OSError:
            pass  # 缓存写不进去不影响主流程，下回再算

    def _refresh_stats_async(self) -> None:
        with self._stats_lock:
            if self._stats_busy:
                return
            self._stats_busy = True

        def worker() -> None:
            try:
                self._compute_sqlite_stats()
            except Exception:  # noqa: BLE001 - 后台刷新失败不该影响请求
                pass
            finally:
                with self._stats_lock:
                    self._stats_busy = False

        threading.Thread(target=worker, name="sqlite-stats", daemon=True).start()

    def counts(self) -> dict[str, int]:
        """元数据计数 + 日线行数（按当前后端统计）。"""
        result = self.meta.counts(include_bars=False)
        result["bars"] = (
            self.bar_stats()["rows"] if self.backend == "sqlite" else self.bars_store.count()
        )
        return result

    # ------------------------------------------------------------------ #
    # 其余元数据方法全部委托
    # ------------------------------------------------------------------ #
    def __getattr__(self, name: str) -> Any:
        # __init__ 尚未执行完时 meta 还不存在，避免递归
        meta = self.__dict__.get("meta")
        if meta is None:
            raise AttributeError(name)
        return getattr(meta, name)
