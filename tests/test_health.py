"""数据体检的判定逻辑测试。

体检本身不产生数据，容易写成「看起来什么都查了、实际一个都查不出来」。
这里逐项喂一份坏数据，确认它真的会被点出来——每条断言都对应一个具体判据。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from data import health
from data.core.config import SyncConfig
from data.store.sqlite import MetaStore

DAYS = ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"]


@pytest.fixture()
def config(tmp_path: Path) -> SyncConfig:
    cfg = SyncConfig(root=tmp_path / "akshare_data")
    cfg.ensure_dirs()
    return cfg


def _seed(store: MetaStore, symbols: list[str] | None = None, factor: float = 1.0) -> None:
    """造一份干净数据：日历 + 标的 + 日线 + 因子，行数/区间与元数据自洽。"""
    symbols = symbols or ["sh600000", "sz000001"]
    store.save_calendar(DAYS)
    rows = []
    for symbol in symbols:
        px = 10.0
        for i, day in enumerate(DAYS):
            px = px * 1.01
            rows.append(
                (
                    symbol, day,
                    px - 0.05, px + 0.1, px - 0.1, px,   # open/high/low/close
                    1_000_000 + i, px * 1_000_000,
                    factor, px * factor, "股", "test", "2026-11-20 18:00:00",
                )
            )
    store.sqlite_upsert_bars(rows)
    for symbol in symbols:
        store.upsert_symbol({
            "symbol": symbol, "code": symbol[2:], "market": symbol[:2],
            "sec_type": "stock", "list_date": "2010-01-04",
            "daily_start": DAYS[0], "daily_end": DAYS[-1],
            "loaded_bars": len(DAYS), "is_completed": 1, "status": "done",
            "last_sync_at": "2026-11-20 18:00:00",
        })
        store.replace_adj_points(symbol, [(DAYS[0], factor)], source="sina")
        store.mark_adj_written(symbol, len(DAYS))


@pytest.fixture()
def store(config: SyncConfig) -> MetaStore:
    meta = MetaStore(config.db_path)
    _seed(meta)
    return meta


def _by_key(report: health.HealthReport) -> dict[str, health.Check]:
    return {c.key: c for c in report.checks}


def test_clean_data_passes_structural_checks(store: MetaStore, config: SyncConfig) -> None:
    report = health.run_health(store, config, sample=10)
    checks = _by_key(report)

    for key in ("rows.meta", "symbols.coverage", "factor.coverage", "price.ohlc",
                "price.volume", "calendar.dates", "factor.hfq", "factor.events"):
        assert checks[key].grade == health.OK, f"{key}: {checks[key].value} {checks[key].detail}"


def test_detects_bad_ohlc(store: MetaStore, config: SyncConfig) -> None:
    with store.connect() as conn:
        conn.execute("UPDATE daily_bar SET close = high + 1 WHERE trade_date = ?", (DAYS[1],))

    check = _by_key(health.run_health(store, config, sample=5))["price.ohlc"]
    assert check.grade == health.FAIL
    assert "之后" in check.value and "2 行" in check.value


def test_detects_null_factor(store: MetaStore, config: SyncConfig) -> None:
    with store.connect() as conn:
        conn.execute("UPDATE daily_bar SET adj_factor = NULL WHERE trade_date = ?", (DAYS[2],))

    check = _by_key(health.run_health(store, config, sample=5))["factor.coverage"]
    assert check.grade == health.FAIL
    assert any("adj_factor" in line for line in check.detail)


def test_detects_hfq_mismatch(store: MetaStore, config: SyncConfig) -> None:
    with store.connect() as conn:
        conn.execute("UPDATE daily_bar SET hfq_close = hfq_close * 1.5 WHERE trade_date = ?", (DAYS[1],))

    check = _by_key(health.run_health(store, config, sample=5))["factor.hfq"]
    assert check.grade == health.FAIL


def test_detects_factor_change_without_event(store: MetaStore, config: SyncConfig) -> None:
    """因子在某天跳了，事件表却没有任何记录——写因子中断时就是这样。"""
    with store.connect() as conn:
        conn.execute(
            "UPDATE daily_bar SET adj_factor = adj_factor * 2 WHERE trade_date >= ?",
            (DAYS[3],),
        )

    check = _by_key(health.run_health(store, config, sample=5))["factor.events"]
    assert check.grade == health.FAIL
    assert any("无事件" in line for line in check.detail)


def test_event_on_non_trading_day_is_accepted(store: MetaStore, config: SyncConfig) -> None:
    """事件日当天停牌、没有 K 线是常态，判据要按区间而不是按日期相等。"""
    with store.connect() as conn:
        conn.execute("DELETE FROM daily_bar WHERE trade_date = ?", (DAYS[3],))
    store.replace_adj_points("sh600000", [(DAYS[0], 1.0), (DAYS[3], 1.5)], source="sina")

    check = _by_key(health.run_health(store, config, sample=5))["factor.events"]
    assert check.grade == health.OK, check.detail


def test_detects_meta_mismatch(store: MetaStore, config: SyncConfig) -> None:
    with store.connect() as conn:
        conn.execute("UPDATE stock_sync SET loaded_bars = 99 WHERE symbol = 'sh600000'")

    check = _by_key(health.run_health(store, config, sample=5))["rows.meta"]
    assert check.grade == health.WARN
    assert "1 / 2 只不一致" in check.value


def test_detects_zero_volume(store: MetaStore, config: SyncConfig) -> None:
    with store.connect() as conn:
        conn.execute("UPDATE daily_bar SET volume = 0 WHERE trade_date = ?", (DAYS[0],))

    check = _by_key(health.run_health(store, config, sample=5))["price.volume"]
    assert check.grade == health.WARN
    assert "成交量为 0" in check.value


def test_detects_off_calendar_date(store: MetaStore, config: SyncConfig) -> None:
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO daily_bar (symbol, trade_date, open, high, low, close, volume) "
            "VALUES ('sh600000', '2026-11-21', 10, 11, 9, 10, 1000)"
        )

    check = _by_key(health.run_health(store, config, sample=5))["calendar.dates"]
    assert check.grade == health.FAIL
    assert "2026-11-21" in check.value or check.detail


def test_fresh_uses_last_closed_day(store: MetaStore, config: SyncConfig) -> None:
    """日历里没有今天的数据时必须报出来，而不是拿「日线最大值」自我安慰。"""
    later = (date.fromisoformat(DAYS[-1]) + timedelta(days=1)).isoformat()
    store.save_calendar(DAYS + [later])

    check = _by_key(health.run_health(store, config, sample=5))["bars.fresh"]
    assert check.grade == health.FAIL
    assert later in check.value


def test_report_grade_takes_worst(store: MetaStore, config: SyncConfig) -> None:
    check_ok = health.Check("a", "组", "标题", "标准")
    check_warn = health.Check("b", "组", "标题", "标准", grade=health.WARN)
    check_fail = health.Check("c", "组", "标题", "标准", grade=health.FAIL)

    assert health.HealthReport(checks=[check_ok]).grade == health.OK
    assert health.HealthReport(checks=[check_ok, check_warn]).grade == health.WARN
    assert health.HealthReport(checks=[check_warn, check_fail]).grade == health.FAIL
