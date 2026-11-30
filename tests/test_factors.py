"""复权因子回填：阶梯函数、事件点存储、日线回写。

不打网络：数据源用注入的因子点替代，测的是「点 → 行」的套用与落库。
"""

from __future__ import annotations

import numpy as np
import pytest

from data.factors import apply_points, write_factors
from data.store import Store


def _row(symbol: str, trade_date: str, close: float) -> tuple:
    return (
        symbol, trade_date, close, close, close, close,
        100, 1_000.0, None, None, "股", "test", "2026-01-01 00:00:00",
    )


@pytest.fixture()
def store(tmp_path) -> Store:
    db = tmp_path / "var" / "db" / "akshare.sqlite"
    s = Store(db, parquet_root=tmp_path / "var" / "parquet", backend="sqlite")
    s.upsert_bars([
        _row("sh600000", "2024-01-02", 10.0),
        _row("sh600000", "2024-01-03", 10.0),
        _row("sh600000", "2024-01-04", 5.0),   # 10 送 10 的除权日
        _row("sh600000", "2024-01-05", 5.5),
        _row("sz000001", "2024-01-02", 20.0),
    ])
    return s


# --------------------------------------------------------------------------- #
# 阶梯函数
# --------------------------------------------------------------------------- #
def test_apply_points_before_first_event_is_one() -> None:
    factors = apply_points(["2024-01-02", "2024-01-03"], [("2024-01-04", 2.0)])
    assert list(factors) == [1.0, 1.0]


def test_apply_points_steps_on_ex_date() -> None:
    factors = apply_points(
        ["2024-01-03", "2024-01-04", "2024-01-05"], [("2024-01-04", 2.0)]
    )
    # 除权日当天就要乘上去：股东当天拿到的股票已经变多
    assert list(factors) == [1.0, 2.0, 2.0]


def test_apply_points_stacks_multiple_events() -> None:
    factors = apply_points(
        ["2024-01-01", "2024-02-01", "2024-03-01"],
        [("2024-02-01", 1.5), ("2024-03-01", 2.25)],
    )
    assert list(factors) == [1.0, 1.5, 2.25]


def test_apply_points_handles_unsorted_and_empty() -> None:
    assert list(apply_points(["2024-03-01", "2024-01-01"],
                             [("2024-03-01", 2.0), ("2024-02-01", 1.5)])) == [2.0, 1.0]
    assert list(apply_points(["2024-01-01"], [])) == [1.0]
    assert apply_points([], [("2024-01-01", 2.0)]).size == 0


# --------------------------------------------------------------------------- #
# 落库与回写
# --------------------------------------------------------------------------- #
def test_write_factors_fills_both_columns(store: Store) -> None:
    store.meta.replace_adj_points("sh600000", [("2024-01-04", 2.0)], "sina")
    report = write_factors(store, ["sh600000"])

    assert report.rows == 4
    frame = store.bars("sh600000")
    assert list(frame["trade_date"]) == ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    assert list(frame["adj_factor"]) == [1.0, 1.0, 2.0, 2.0]
    # hfq_close = close × factor，且 2024-01-04 没有假跌（10 → 5 送股后仍是 10）
    assert list(frame["hfq_close"]) == [10.0, 10.0, 10.0, 11.0]


def test_write_factors_marks_symbol_written(store: Store) -> None:
    store.meta.replace_adj_points("sh600000", [("2024-01-04", 2.0)], "sina")
    assert "sh600000" in store.meta.adj_symbols(need_write=True)

    write_factors(store, ["sh600000"])
    assert "sh600000" not in store.meta.adj_symbols(need_write=True)
    assert store.meta.adj_summary()["null_rows"] == 1     # 只剩 sz000001 没写


def test_flat_factor_keeps_price_unchanged(store: Store) -> None:
    store.meta.replace_adj_points("sz000001", [("2024-01-02", 1.0)], "flat")
    write_factors(store, ["sz000001"])

    frame = store.bars("sz000001")
    assert frame["adj_factor"].iloc[0] == 1.0
    assert frame["hfq_close"].iloc[0] == pytest.approx(frame["close"].iloc[0])


def test_replace_points_is_idempotent(store: Store) -> None:
    store.meta.replace_adj_points("sh600000", [("2024-01-04", 2.0)], "sina")
    store.meta.replace_adj_points("sh600000", [("2024-01-04", 2.0)], "sina", note="重取")
    assert store.meta.adj_points("sh600000") == [("2024-01-04", 2.0)]

    write_factors(store, ["sh600000"])
    before = store.bars("sh600000")["hfq_close"].to_numpy()
    write_factors(store, ["sh600000"])
    assert np.array_equal(before, store.bars("sh600000")["hfq_close"].to_numpy())


def test_symbols_with_null_factor_lists_untouched(store: Store) -> None:
    store.meta.replace_adj_points("sh600000", [("2024-01-04", 2.0)], "sina")
    write_factors(store, ["sh600000"])

    assert store.meta.symbols_with_null_factor() == ["sz000001"]
