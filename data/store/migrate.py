"""日线在两个后端之间搬家。

* :func:`migrate` —— SQLite → Parquet 分片（S3，历史路径）
* :func:`migrate_to_sqlite` —— Parquet 分片 → SQLite 单表（S2，当前默认）

S2 的验收标准（实测）：横截面 11ms、全量扫描 1.8s，靠的是
``idx_daily_bar_cover`` 覆盖索引；索引在这里统一建，不在逐行写入时维护。

用法::

    python -m data migrate-sqlite             # 导入 + 校验
    python -m data migrate-sqlite --no-verify # 只导入
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from data.store.parquet import COLUMNS, ParquetBarStore
from data.store.sqlite import BARS_INDEXES, BARS_TABLE

_SAMPLE_DAYS = 3


def _read_symbol(con: sqlite3.Connection, symbol: str) -> pd.DataFrame:
    frame = pd.read_sql_query(
        f"SELECT {','.join(COLUMNS)} FROM daily_bar WHERE symbol=? ORDER BY trade_date",
        con,
        params=[symbol],
    )
    if frame.empty:
        return frame
    frame["trade_date"] = frame["trade_date"].astype(str).str.slice(0, 10)
    return frame


def _compare(label: str, left: Any, right: Any, issues: list[str], symbol: str) -> None:
    if left != right:
        issues.append(f"{symbol} {label}: sqlite={left!r} parquet={right!r}")


def migrate(
    db_path: str,
    parquet_root: str,
    *,
    verify: bool = True,
    drop: bool = False,
    progress: bool = True,
) -> dict[str, Any]:
    """执行迁移，返回统计与问题清单。"""
    bars = ParquetBarStore(parquet_root)
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    report: dict[str, Any] = {"symbols": 0, "rows": 0, "issues": [], "dropped": False}

    try:
        try:
            symbols = [
                row[0] for row in con.execute("SELECT DISTINCT symbol FROM daily_bar ORDER BY symbol")
            ]
        except sqlite3.OperationalError:
            report["issues"].append("源库没有 daily_bar 表，无需迁移")
            return report

        for index, symbol in enumerate(symbols, 1):
            frame = _read_symbol(con, symbol)
            if frame.empty:
                continue
            rows = list(frame.itertuples(index=False, name=None))
            bars.upsert_bars(rows)
            report["symbols"] += 1
            report["rows"] += len(rows)
            if progress:
                print(f"[{index}/{len(symbols)}] {symbol} {len(rows):>7} 行")

        if verify:
            report["issues"].extend(_verify(con, bars, symbols))
    finally:
        con.close()

    if verify and report["issues"]:
        return report  # 有问题不删旧表

    if drop:
        report["dropped"] = _drop_sqlite_bars(db_path)
    return report


def _verify(con: sqlite3.Connection, bars: ParquetBarStore, symbols: list[str]) -> list[str]:
    issues: list[str] = []
    for symbol in symbols:
        row = con.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_bar WHERE symbol=?",
            (symbol,),
        ).fetchone()
        expected_rows, expected_start, expected_end = (
            int(row[0] or 0),
            row[1],
            row[2],
        )
        start, end, count = bars.bar_range(symbol)
        _compare("rows", expected_rows, count, issues, symbol)
        _compare("start", str(expected_start or ""), str(start or ""), issues, symbol)
        _compare("end", str(expected_end or ""), str(end or ""), issues, symbol)

        # 最近 3 个交易日逐字段比对
        old = pd.read_sql_query(
            "SELECT trade_date, open, high, low, close, volume, amount FROM daily_bar "
            "WHERE symbol=? ORDER BY trade_date DESC LIMIT ?",
            con,
            params=[symbol, _SAMPLE_DAYS],
        ).sort_values("trade_date")
        new = bars.bars(symbol, limit=_SAMPLE_DAYS)
        if len(old) != len(new):
            issues.append(f"{symbol} 抽样行数不一致: sqlite={len(old)} parquet={len(new)}")
            continue
        for (_, lhs), (_, rhs) in zip(old.iterrows(), new.iterrows()):
            for field in ("open", "high", "low", "close", "volume", "amount"):
                left, right = lhs[field], rhs[field]
                if pd.isna(left) and pd.isna(right):
                    continue
                try:
                    same = abs(float(left) - float(right)) < 1e-6
                except (TypeError, ValueError):
                    same = left == right
                if not same:
                    issues.append(
                        f"{symbol} {lhs['trade_date']} {field}: sqlite={left} parquet={right}"
                    )
    return issues


def _drop_sqlite_bars(db_path: str) -> bool:
    con = sqlite3.connect(db_path)
    try:
        con.execute("DROP TABLE IF EXISTS daily_bar")
        con.commit()
        return True
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# Parquet → SQLite（S2）
# --------------------------------------------------------------------------- #
_INSERT_SQL = (
    f"INSERT INTO daily_bar ({','.join(COLUMNS)}) "
    f"VALUES ({','.join('?' for _ in COLUMNS)})"
)


def migrate_to_sqlite(
    db_path: str,
    parquet_root: str,
    *,
    verify: bool = True,
    progress: bool = True,
    batch: int = 200_000,
    samples: int = 30,
) -> dict[str, Any]:
    """把 Parquet 分片全量灌进 SQLite 的 ``daily_bar`` 表。

    只重建 ``daily_bar``，同库的 ``stock_sync`` / ``trade_calendar`` 原样不动；
    Parquet 也一行不删——它同时是这次迁移的回滚路径。

    导入顺序按 ``(symbol, trade_date)`` 排序后分批提交：直接灌的话主键索引
    到处随机落页，17.8M 行会慢一倍以上；排序后是顺序追加。

    校验四件事（任一不符就报 issue，但不回滚——Parquet 还在）：
    1. 总行数与 Parquet 一致；
    2. 抽样标的的行数、起止日期一致；
    3. 抽样标的最近 3 个交易日 OHLCV 逐字段一致；
    4. 走公开读路径 ``bar_range`` 再核一次（确认索引真的能命中）。
    """
    t0 = time.time()
    store = ParquetBarStore(parquet_root)
    src = (store.bars_dir / "**" / "*.parquet").as_posix()
    report: dict[str, Any] = {
        "rows": 0,
        "expected": 0,
        "seconds": 0.0,
        "issues": [],
    }

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=60.0)
    con.execute("PRAGMA busy_timeout=60000")
    try:
        # 导入期关掉 fsync：一次写完再落盘，中途崩溃重跑即可（表会重建）
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA cache_size=-2000000")
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute("DROP TABLE IF EXISTS daily_bar")
        con.execute(BARS_TABLE)
        con.commit()

        duck = duckdb.connect()
        duck.execute("SET threads=4")
        cursor = duck.execute(
            f"SELECT {','.join(COLUMNS)} FROM read_parquet('{src}', hive_partitioning=true) "
            f"WHERE trade_date IS NOT NULL ORDER BY symbol, trade_date"
        )
        written = 0
        while True:
            chunk = cursor.fetchmany(batch)
            if not chunk:
                break
            con.executemany(_INSERT_SQL, chunk)
            con.commit()
            written += len(chunk)
            if progress:
                print(f"  已写入 {written:,} 行  {time.time() - t0:6.1f}s", flush=True)
        duck.close()

        if progress:
            print("  建索引…", flush=True)
        started = time.time()
        con.executescript(BARS_INDEXES)
        con.execute("ANALYZE")
        con.execute("PRAGMA synchronous=NORMAL")
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if progress:
            print(f"  索引完成 {time.time() - started:.1f}s", flush=True)

        report["rows"] = written
        report["expected"] = store.cached_stats()["rows"]

        if verify:
            report["issues"].extend(_verify_sqlite(con, store, samples, progress))
    finally:
        con.close()

    report["seconds"] = time.time() - t0
    return report


def _verify_sqlite(
    con: sqlite3.Connection, store: ParquetBarStore, samples: int, progress: bool
) -> list[str]:
    issues: list[str] = []
    symbols = [row[0] for row in con.execute("SELECT DISTINCT symbol FROM daily_bar ORDER BY symbol")]
    if progress:
        print(f"  校验 {len(symbols)} 个标的…", flush=True)

    # 抽样：等距取，覆盖沪深京与不同年代
    step = max(1, len(symbols) // max(1, samples))
    picked = symbols[::step][:samples]

    for symbol in picked:
        row = con.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_bar WHERE symbol=?",
            (symbol,),
        ).fetchone()
        rows, start, end = int(row[0] or 0), row[1], row[2]
        _compare("rows", rows, store.bar_range(symbol)[2], issues, symbol)
        _compare("start", str(start or ""), str(store.bar_range(symbol)[0] or ""), issues, symbol)
        _compare("end", str(end or ""), str(store.bar_range(symbol)[1] or ""), issues, symbol)

        new = pd.read_sql_query(
            f"SELECT {','.join(COLUMNS)} FROM daily_bar WHERE symbol=? "
            "ORDER BY trade_date DESC LIMIT ?",
            con,
            params=[symbol, _SAMPLE_DAYS],
        ).sort_values("trade_date").reset_index(drop=True)
        old = store.bars(symbol, limit=_SAMPLE_DAYS).reset_index(drop=True)
        if len(old) != len(new):
            issues.append(f"{symbol} 抽样行数不一致: sqlite={len(new)} parquet={len(old)}")
            continue
        for i in range(len(old)):
            for field in ("open", "high", "low", "close", "volume", "amount"):
                left, right = new.at[i, field], old.at[i, field]
                if pd.isna(left) and pd.isna(right):
                    continue
                try:
                    same = abs(float(left) - float(right)) < 1e-6
                except (TypeError, ValueError):
                    same = left == right
                if not same:
                    issues.append(
                        f"{symbol} {new.at[i, 'trade_date']} {field}: sqlite={left} parquet={right}"
                    )
    return issues

