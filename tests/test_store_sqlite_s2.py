"""S2 后端（SQLite 单表）验收测试：迁移、覆盖索引、概览缓存。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from data.store import Store
from data.store.migrate import migrate_to_sqlite
from data.store.parquet import ParquetBarStore


def _row(symbol: str, trade_date: str, close: float = 10.0, volume: int = 100) -> tuple:
    return (
        symbol,
        trade_date,
        9.5, 11.0, 9.0,
        close,
        volume,
        1_000_000.0,
        None,
        None,
        "股",
        "test",
        "2026-01-01 00:00:00",
    )


@pytest.fixture()
def seeded(tmp_path: Path) -> tuple[Path, Path]:
    """一个装着 3 只票 / 6 行的 Parquet 目录 + 空的白板库路径。"""
    root = tmp_path / "var"
    parquet_root = root / "parquet"
    bars = ParquetBarStore(parquet_root)
    bars.upsert_bars([
        _row("sh600000", "2024-01-02", 10.0),
        _row("sh600000", "2024-01-03", 10.5),
        _row("sh600000", "2024-01-04", 10.8),
        _row("sz000001", "2024-01-02", 12.0),
        _row("sz000001", "2024-01-03", 11.8),
        _row("bj430047", "2024-01-02", 8.0),
    ])
    return root / "db" / "akshare.sqlite", parquet_root


def test_migrate_imports_all_rows_and_builds_cover_index(seeded) -> None:
    db, parquet_root = seeded
    report = migrate_to_sqlite(str(db), str(parquet_root), progress=False)

    assert report["issues"] == []
    assert report["rows"] == 6
    assert report["expected"] == 6

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM daily_bar").fetchone()[0] == 6
        indexes = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='daily_bar'"
        )}
    # 横截面达标的关键：覆盖索引必须在
    assert "idx_daily_bar_cover" in indexes
    assert "idx_daily_bar_date" in indexes


def test_sqlite_backend_reads_what_was_migrated(seeded) -> None:
    db, parquet_root = seeded
    migrate_to_sqlite(str(db), str(parquet_root), progress=False)

    store = Store(db, parquet_root=parquet_root, backend="sqlite")
    frame = store.bars("sh600000")
    assert list(frame["trade_date"]) == ["2024-01-02", "2024-01-03", "2024-01-04"]
    assert frame["close"].tolist() == [10.0, 10.5, 10.8]

    # limit 取最近 N 根，且仍按升序返回
    recent = store.bars("sh600000", limit=2)
    assert list(recent["trade_date"]) == ["2024-01-03", "2024-01-04"]

    assert store.bar_range("sh600000") == ("2024-01-02", "2024-01-04", 3)


def test_cross_section_uses_covering_index(seeded) -> None:
    db, parquet_root = seeded
    migrate_to_sqlite(str(db), str(parquet_root), progress=False)

    with sqlite3.connect(db) as conn:
        plan = " | ".join(
            r[3] for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT symbol, close, volume, amount "
                "FROM daily_bar WHERE trade_date=?",
                ("2024-01-02",),
            )
        )
    assert "COVERING INDEX" in plan.upper()


def test_bar_stats_is_cached_to_disk(seeded) -> None:
    db, parquet_root = seeded
    migrate_to_sqlite(str(db), str(parquet_root), progress=False)
    store = Store(db, parquet_root=parquet_root, backend="sqlite")

    stats = store.bar_stats()
    assert stats["rows"] == 6
    assert stats["symbols"] == 3
    assert (stats["start"], stats["end"]) == ("2024-01-02", "2024-01-04")
    assert store._stats_path.is_file(), "概览应落盘，否则每次刷新都要全表 COUNT"

    # 第二次直接命中缓存（不重算），且 max_age<=0 能强制重算
    assert store.bar_stats()["cached_at"] == pytest.approx(stats["cached_at"])
    assert store.bar_stats(max_age=0)["rows"] == 6


def test_counts_uses_cached_rows_not_full_scan(seeded) -> None:
    db, parquet_root = seeded
    migrate_to_sqlite(str(db), str(parquet_root), progress=False)
    store = Store(db, parquet_root=parquet_root, backend="sqlite")

    counts = store.counts()
    assert counts["bars"] == 6
    assert counts["symbols"] == 0     # 元数据表为空，但日线照样计得出来


def test_cross_section_same_answer_on_both_backends(seeded) -> None:
    db, parquet_root = seeded
    migrate_to_sqlite(str(db), str(parquet_root), progress=False)

    sqlite = Store(db, parquet_root=parquet_root, backend="sqlite")
    parquet = Store(db, parquet_root=parquet_root, backend="parquet")

    left = sqlite.cross_section("2024-01-02")
    right = parquet.cross_section("2024-01-02")

    assert list(left["symbol"]) == ["bj430047", "sh600000", "sz000001"]  # 按 symbol 排序
    merged = left.merge(right, on="symbol", suffixes=("_s", "_p"))
    assert len(merged) == 3
    for field in ("close", "volume", "amount"):
        assert (merged[f"{field}_s"] == merged[f"{field}_p"]).all()


def test_from_config_follows_storage_setting(tmp_path: Path) -> None:
    """配置说 sqlite，各进程就必须都用 sqlite。

    曾经的 bug：调度器写死 ``Store(config.db_path)``，配置切到 sqlite 后同步仍往
    Parquet 写，页面读 SQLite，两边悄悄分叉。
    """
    from data.core.config import SyncConfig

    config = SyncConfig(root=tmp_path / "var")
    config.storage = "sqlite"
    assert Store.from_config(config).backend == "sqlite"

    config.storage = "parquet"
    assert Store.from_config(config).backend == "parquet"


def test_build_syncer_uses_configured_backend(tmp_path: Path) -> None:
    from data.akshare.scheduler import build_syncer
    from data.core.config import SyncConfig

    config = SyncConfig(root=tmp_path / "var")
    config.storage = "sqlite"
    assert build_syncer(config).store.backend == "sqlite"
