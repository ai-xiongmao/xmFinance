"""Parquet 分片存储的验收测试（不联网、不依赖通达信目录）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from data.store import Store
from data.store.migrate import migrate
from data.store.parquet import ParquetBarStore


def _row(symbol: str, trade_date: str, close: float = 10.0, volume: int = 100) -> tuple:
    """构造与 daily_bar 列顺序一致的一行。"""
    return (
        symbol,
        trade_date,
        9.5,          # open
        11.0,         # high
        9.0,          # low
        close,
        volume,
        1_000_000.0,  # amount
        None,         # adj_factor
        None,         # hfq_close
        "股",         # volume_unit
        "test",       # source
        "2026-01-01 00:00:00",
    )


@pytest.fixture()
def bars(tmp_path: Path) -> ParquetBarStore:
    return ParquetBarStore(tmp_path / "parquet")


def test_write_and_read(bars: ParquetBarStore) -> None:
    assert bars.upsert_bars([_row("sh600000", "2024-01-02"), _row("sh600000", "2024-01-03")]) == 2
    frame = bars.bars("sh600000")
    assert len(frame) == 2
    assert list(frame["trade_date"]) == ["2024-01-02", "2024-01-03"]
    assert frame["close"].tolist() == [10.0, 10.0]


def test_split_by_year(bars: ParquetBarStore) -> None:
    bars.upsert_bars([
        _row("sh600000", "2023-12-29"),
        _row("sh600000", "2024-01-02"),
        _row("sh000001", "2024-01-02"),
    ])
    files = sorted(p for p in bars.bars_dir.rglob("*.parquet"))
    # 2 个标的 × (2023, 2024) 中的实际组合 = 3 个分片
    assert len(files) == 3
    assert (bars.bars_dir / "symbol=sh600000" / "year=2024" / "part.parquet").is_file()


def test_upsert_is_idempotent_and_overwrites(bars: ParquetBarStore) -> None:
    bars.upsert_bars([_row("sh600000", "2024-01-02", close=10.0)])
    bars.upsert_bars([_row("sh600000", "2024-01-02", close=12.5)])  # 同一天重写

    frame = bars.bars("sh600000")
    assert len(frame) == 1, "重复写同一天不应产生重复行"
    assert frame["close"].iloc[0] == pytest.approx(12.5), "后写的数据应覆盖先写的"


def test_limit_returns_latest_bars(bars: ParquetBarStore) -> None:
    dates = [f"2024-01-{d:02d}" for d in range(1, 11)]
    bars.upsert_bars([_row("sh600000", d, close=float(i)) for i, d in enumerate(dates)])

    frame = bars.bars("sh600000", limit=3)
    assert list(frame["trade_date"]) == ["2024-01-08", "2024-01-09", "2024-01-10"]
    assert frame["trade_date"].is_monotonic_increasing, "取最近 N 根后仍应是正序"


def test_date_range_and_empty_symbol(bars: ParquetBarStore) -> None:
    bars.upsert_bars([_row("sh600000", "2024-01-02"), _row("sh600000", "2024-03-01")])

    assert bars.bar_range("sh600000") == ("2024-01-02", "2024-03-01", 2)
    assert bars.bar_range("sh999999") == (None, None, 0)

    frame = bars.bars("sh600000", start="2024-02-01")
    assert len(frame) == 1 and frame["trade_date"].iloc[0] == "2024-03-01"

    empty = bars.bars("sh999999")
    assert empty.empty
    assert "close" in empty.columns  # 空表也要有稳定列，前端不会因 KeyError 崩


def test_stats_reports_rows_and_partitions(bars: ParquetBarStore) -> None:
    bars.upsert_bars([_row("sh600000", "2024-01-02"), _row("sh000001", "2024-01-02")])
    stats = bars.stats(max_age=0)
    assert stats["rows"] == 2
    assert stats["symbols"] == 2
    assert stats["partitions"] == 2
    assert stats["start"] == "2024-01-02"


def test_store_facade_switches_backend(tmp_path: Path) -> None:
    """门面在两种后端下返回同样的形状，调用方无需感知。"""
    db = tmp_path / "db" / "akshare.sqlite"
    parquet = Store(db, parquet_root=tmp_path / "parquet", backend="parquet")
    sqlite = Store(db, parquet_root=tmp_path / "ignored", backend="sqlite")

    parquet.upsert_bars([_row("sh600000", "2024-01-02", close=8.8)])
    sqlite.upsert_bars([_row("sh600001", "2024-01-02", close=3.3)])

    assert parquet.bars("sh600000")["close"].iloc[0] == pytest.approx(8.8)
    assert sqlite.bars("sh600001")["close"].iloc[0] == pytest.approx(3.3)
    # 两个后端的行数各自独立统计
    assert parquet.bar_stats()["rows"] == 1
    assert sqlite.bar_stats()["rows"] == 1


def test_migrate_from_sqlite_verifies(tmp_path: Path) -> None:
    db = tmp_path / "db" / "akshare.sqlite"
    seed = Store(db, parquet_root=tmp_path / "unused", backend="sqlite")
    seed.upsert_bars([
        _row("sh600000", "2024-01-02", close=10.0),
        _row("sh600000", "2024-01-03", close=10.5),
        _row("sh000001", "2024-01-03", close=3000.0),
    ])

    report = migrate(str(db), str(tmp_path / "parquet"), verify=True, drop=False, progress=False)

    assert report["issues"] == []
    assert report["rows"] == 3
    assert report["symbols"] == 2

    parquet = ParquetBarStore(tmp_path / "parquet")
    assert parquet.bar_range("sh600000") == ("2024-01-02", "2024-01-03", 2)
    assert parquet.bars("sh000001")["close"].iloc[0] == pytest.approx(3000.0)


def test_migrate_drop_removes_old_table(tmp_path: Path) -> None:
    db = tmp_path / "db" / "akshare.sqlite"
    seed = Store(db, parquet_root=tmp_path / "unused", backend="sqlite")
    seed.upsert_bars([_row("sh600000", "2024-01-02")])

    report = migrate(str(db), str(tmp_path / "parquet"), verify=True, drop=True, progress=False)
    assert report["dropped"] is True

    con = sqlite3.connect(db)
    try:
        left = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='daily_bar'"
        ).fetchone()
    finally:
        con.close()
    assert left is None
