"""日线 Parquet 分片存储（S3）。

布局::

    <root>/bars/symbol=sh600000/year=2024/part.parquet

为什么按 ``(symbol, year)`` 分片
--------------------------------
* 单只票一年约 245 行、10 KB 左右，读一个标的只打开 1~36 个小文件，
  好过在 4000 万行的单表上做范围扫描；
* 增量同步只涉及最近 1~2 个年份，回填按年推进，**每次只重写受影响的分片**；
* DuckDB 直接把目录当表查（``read_parquet`` + Hive 分区），支持分区裁剪，
  不需要额外建索引，也不会和采集进程抢 SQLite 的写锁。

写一致性
--------
同一 ``(symbol, year)`` 的写入是「读旧分片 → 合并去重（新值优先）→ 整片重写」，
单进程内加文件级锁；采集与 API 分属两个进程，靠「整片原子替换」保证读到的是
完整文件而不是写了一半的内容。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

import duckdb
import pandas as pd

# 落盘列顺序（也是对外契约的一部分）
COLUMNS = [
    "symbol",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "adj_factor",
    "hfq_close",
    "volume_unit",
    "source",
    "fetched_at",
]

_FLOAT_COLS = ["open", "high", "low", "close", "amount", "adj_factor", "hfq_close"]
_STR_COLS = ["symbol", "trade_date", "volume_unit", "source", "fetched_at"]

# 每年一个分片，同一进程内串行写，避免并发重写同一文件
_WRITE_LOCK = threading.Lock()

# DuckDB 连接创建约 50ms，比一次小文件扫描还贵。每线程复用一个内存连接，
# 只读 Parquet 不涉及写锁，线程间互不干扰。
_LOCAL = threading.local()

# 「分片数 + 体积 + 总行数」只有全库聚合能给，对 7.9 万个分片跑一次约 40 秒。
# 这组数字只用于概览展示，没必要每次请求都算：结果落盘成 ``.stats.json``，
# 读的时候直接命中，过期了交给后台线程重算，请求永远不等它。
_STATS_FILE = ".stats.json"
_STATS_TTL = 1800.0


def _connection() -> duckdb.DuckDBPyConnection:
    con = getattr(_LOCAL, "con", None)
    if con is None:
        con = duckdb.connect()
        try:
            con.execute("SET threads=4")
        except Exception:  # noqa: BLE001 - 老版本不支持该设置时忽略
            pass
        _LOCAL.con = con
    return con


def _empty_frame() -> pd.DataFrame:
    """带稳定 dtype 的空表，保证 parquet 读写与 SQLite 路径返回一致。"""
    frame = pd.DataFrame({col: pd.Series(dtype="object") for col in _STR_COLS})
    for col in _FLOAT_COLS:
        frame[col] = pd.Series(dtype="float64")
    frame["volume"] = pd.Series(dtype="Int64")
    return frame[COLUMNS]


def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
    """统一 dtype，避免同一分片两次写入 schema 冲突。"""
    out = frame.copy()
    for col in _STR_COLS:
        if col not in out.columns:
            out[col] = None
        out[col] = out[col].astype("object").where(out[col].notna(), None).astype("string")
    for col in _FLOAT_COLS:
        out[col] = pd.to_numeric(out.get(col), errors="coerce").astype("float64")
    out["volume"] = pd.to_numeric(out.get("volume"), errors="coerce").astype("Int64")
    out["trade_date"] = out["trade_date"].astype("string").str.slice(0, 10)
    return out[COLUMNS]


class ParquetBarStore:
    """按 ``symbol/year`` 分片的日线仓库。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        # 进程内缓存：同一进程重复调用不必读盘
        self._stats_cache: tuple[float, dict[str, Any]] | None = None
        self._stats_path = self.root / _STATS_FILE
        self._stats_lock = threading.Lock()
        self._stats_busy = False

    # ------------------------------------------------------------------ #
    # 路径
    # ------------------------------------------------------------------ #
    @property
    def bars_dir(self) -> Path:
        return self.root / "bars"

    def _partition_dir(self, symbol: str, year: int) -> Path:
        return self.bars_dir / f"symbol={symbol}" / f"year={int(year)}"

    def _partition_file(self, symbol: str, year: int) -> Path:
        return self._partition_dir(symbol, year) / "part.parquet"

    def _glob(self, symbol: str | None = None) -> str:
        base = self.bars_dir if symbol is None else self.bars_dir / f"symbol={symbol}"
        return (base / "**" / "*.parquet").as_posix()

    def _has_files(self, symbol: str | None = None) -> bool:
        base = self.bars_dir if symbol is None else self.bars_dir / f"symbol={symbol}"
        if not base.is_dir():
            return False
        for _, _, files in os.walk(base):
            if any(name.endswith(".parquet") for name in files):
                return True
        return False

    # ------------------------------------------------------------------ #
    # 写
    # ------------------------------------------------------------------ #
    def upsert_bars(self, rows: Sequence[Sequence[Any]]) -> int:
        """写入或覆盖日线。返回传入行数（含被覆盖的重复行）。"""
        if not rows:
            return 0

        frame = _normalize(pd.DataFrame(list(rows), columns=COLUMNS))
        frame = frame.assign(year=frame["trade_date"].str.slice(0, 4))
        frame = frame[frame["year"].notna() & (frame["year"] != "")]
        if frame.empty:
            return 0

        written = 0
        with _WRITE_LOCK:
            for (symbol, year), part in frame.groupby(["symbol", "year"], sort=False):
                written += self._write_partition(str(symbol), int(str(year)), part)
            self._stats_cache = None  # 有新数据，概览缓存失效
        return written

    def _write_partition(self, symbol: str, year: int, part: pd.DataFrame) -> int:
        path = self._partition_file(symbol, year)
        part = part.drop(columns=["year"], errors="ignore")

        if path.is_file():
            try:
                old = pd.read_parquet(path)
                merged = pd.concat([old, part], ignore_index=True)
            except Exception:  # noqa: BLE001 - 分片损坏时以新数据为准，不让整轮同步失败
                merged = part
        else:
            merged = part

        merged = _normalize(merged)
        merged = merged.drop_duplicates(subset=["trade_date"], keep="last")
        merged = merged.sort_values("trade_date")

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        merged.to_parquet(tmp, index=False, compression="zstd")
        os.replace(tmp, path)  # 原子替换：读端不会看到半个文件
        return len(part)

    # ------------------------------------------------------------------ #
    # 读
    # ------------------------------------------------------------------ #
    def bars(
        self,
        symbol: str,
        start: str | None = None,
        end: str | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        if not self._has_files(symbol):
            return _empty_frame()

        where: list[str] = []
        if start:
            where.append(f"trade_date >= '{start}'")
        if end:
            where.append(f"trade_date <= '{end}'")
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        select = ", ".join(COLUMNS)

        con = _connection()
        if limit:
            # 取最近 N 根：先倒序截断，再翻回正序
            sql = (
                f"SELECT {select} FROM read_parquet('{self._glob(symbol)}', hive_partitioning=true)"
                f"{clause} ORDER BY trade_date DESC LIMIT {int(limit)}"
            )
            frame = con.execute(f"SELECT * FROM ({sql}) ORDER BY trade_date").df()
        else:
            sql = (
                f"SELECT {select} FROM read_parquet('{self._glob(symbol)}', hive_partitioning=true)"
                f"{clause} ORDER BY trade_date"
            )
            frame = con.execute(sql).df()

        return frame.reset_index(drop=True)

    def bar_range(self, symbol: str) -> tuple[str | None, str | None, int]:
        if not self._has_files(symbol):
            return None, None, 0
        row = _connection().execute(
            f"SELECT MIN(trade_date), MAX(trade_date), COUNT(*) "
            f"FROM read_parquet('{self._glob(symbol)}', hive_partitioning=true)"
        ).fetchone()
        return (row[0], row[1], int(row[2] or 0))

    def count(self) -> int:
        if not self._has_files():
            return 0
        row = _connection().execute(
            f"SELECT COUNT(*) FROM read_parquet('{self._glob()}', hive_partitioning=true)"
        ).fetchone()
        return int(row[0] or 0)

    def cross_section(
        self, trade_date: str, columns: Sequence[str] = ("symbol", "close", "volume", "amount")
    ) -> pd.DataFrame:
        """某一天的全市场横截面。

        注意 Parquet 分片按 ``symbol/year`` 组织，一天的数据散在 5000+ 个文件里，
        这个查询要摊开整个目录（实测约 40 秒）——这也是 S3 最终被 S2 取代的原因。
        功能上保留，供 ``storage=parquet`` 回滚时使用。
        """
        if not self._has_files():
            return pd.DataFrame(columns=list(columns))
        cols = ",".join(columns)
        return _connection().execute(
            f"SELECT {cols} FROM read_parquet('{self._glob()}', hive_partitioning=true) "
            f"WHERE trade_date=? ORDER BY symbol",
            [trade_date],
        ).fetchdf()

    def symbols(self) -> list[str]:
        if not self.bars_dir.is_dir():
            return []
        return sorted(
            child.name.split("=", 1)[1]
            for child in self.bars_dir.iterdir()
            if child.is_dir() and child.name.startswith("symbol=")
        )

    # ------------------------------------------------------------------ #
    # 概览（全库聚合很贵：结果落盘，读缓存 + 后台刷新）
    # ------------------------------------------------------------------ #
    def stats(self, max_age: float = 5.0) -> dict[str, Any]:
        """精确概览：分片数、标的数、总行数、起止日期、占用空间。

        对 7.9 万个分片做一次 COUNT 约 40 秒，因此这里算完就落盘到
        ``<root>/.stats.json``；页面请走 :meth:`cached_stats`，不要直接调本方法。
        ``max_age<=0`` 表示强制重算。
        """
        now = time.time()
        cached = self._stats_cache
        if cached and max_age > 0 and now - cached[0] < max_age:
            return dict(cached[1])

        files = 0
        size = 0
        if self.bars_dir.is_dir():
            for path in self.bars_dir.rglob("*.parquet"):
                files += 1
                size += path.stat().st_size

        start = end = None
        rows = 0
        symbols = 0
        if files:
            row = _connection().execute(
                f"SELECT COUNT(*), MIN(trade_date), MAX(trade_date), COUNT(DISTINCT symbol) "
                f"FROM read_parquet('{self._glob()}', hive_partitioning=true)"
            ).fetchone()
            rows, start, end = int(row[0] or 0), row[1], row[2]
            symbols = int(row[3] or 0)

        result = {
            "partitions": files,
            "symbols": symbols,
            "rows": rows,
            "start": start,
            "end": end,
            "bytes": size,
        }
        self._stats_cache = (now, result)
        self._write_stats(result)
        return dict(result)

    def cached_stats(self, max_age: float = _STATS_TTL) -> dict[str, Any]:
        """概览的廉价入口：有落盘结果就直接返回，过期则后台重算。

        * 有缓存（无论多旧）→ 立即返回，不阻塞请求；
        * 无缓存 → 同步算一次（首次运行／缓存被删才走这里）；
        * 缓存比 ``max_age`` 旧 → 起一个后台线程重算，本次仍返回旧值。
        """
        payload = self._read_stats()
        if payload is None:
            return self.stats(max_age=0)

        result = {key: payload.get(key) for key in ("partitions", "symbols", "rows", "start", "end", "bytes")}
        result["rows"] = int(result["rows"] or 0)
        result["partitions"] = int(result["partitions"] or 0)
        result["symbols"] = int(result["symbols"] or 0)
        result["bytes"] = int(result["bytes"] or 0)
        result["cached_at"] = payload.get("at")

        age = time.time() - float(payload.get("at") or 0)
        if max_age > 0 and age > max_age:
            self._refresh_stats_async()
        return result

    def _read_stats(self) -> dict[str, Any] | None:
        try:
            payload = json.loads(self._stats_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _write_stats(self, payload: dict[str, Any]) -> None:
        try:
            body = dict(payload, at=time.time())
            tmp = self._stats_path.with_name(_STATS_FILE + ".tmp")
            tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._stats_path)  # 原子替换，读端不会读到半个文件
        except OSError:
            pass  # 缓存写不进去不影响主流程，下回再算

    def _refresh_stats_async(self) -> None:
        """后台重算概览。解析 7.9 万个文件要几十秒，绝不放在请求线程里。"""
        with self._stats_lock:
            if self._stats_busy:
                return
            self._stats_busy = True

        def worker() -> None:
            try:
                self.stats(max_age=0)
            except Exception:  # noqa: BLE001 - 后台刷新失败不该影响请求
                pass
            finally:
                with self._stats_lock:
                    self._stats_busy = False

        threading.Thread(target=worker, name="parquet-stats", daemon=True).start()
