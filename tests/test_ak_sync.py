"""AKShare 同步逻辑的离线测试。

不访问网络的：用一个假的 source 提供确定性的行情，专测容易出错的地方——
倒序游标推进、剩余交易日计算、幂等重跑、收盘前不当成完整交易日落库。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from data.core.config import SyncConfig
from data.store import Store
from data.akshare.syncer import Syncer, infer_sec_type

# 2026-11-02 ~ 2026-11-20 之间的工作日，避开节假日麻烦
TRADING_DAYS = [
    "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06",
    "2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13",
    "2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20",
]
LIST_DATE = "2026-11-02"


class FakeSource:
    """返回固定区间的行情，模拟一次请求拿到全部历史。"""

    def __init__(self, symbol: str = "sh000001", stop: str | None = None) -> None:
        self.symbol = symbol
        self.stop = stop
        self.requests = 0
        self.calls = 0

    def calendar(self) -> pd.DataFrame:
        self.calls += 1
        return pd.DataFrame({"trade_date": TRADING_DAYS})

    def daily(self, symbol: str, sec_type: str) -> pd.DataFrame:
        self.calls += 1
        self.requests += 1
        days = [d for d in TRADING_DAYS if self.stop is None or d <= self.stop]
        n = len(days)
        return pd.DataFrame({
            "trade_date": days,
            "open": [100.0 + i for i in range(n)],
            "high": [101.0 + i for i in range(n)],
            "low": [99.0 + i for i in range(n)],
            "close": [100.5 + i for i in range(n)],
            "volume": [10_000_000 + i for i in range(n)],
            "amount": [1_005_000_000.0 + i for i in range(n)],
        })

    def index_catalog(self) -> pd.DataFrame:
        return pd.DataFrame({"code": ["000001"], "name": ["上证指数"],
                             "publish_date": [LIST_DATE]})

    def stock_catalog(self, include_delisted: bool = True) -> pd.DataFrame:
        return pd.DataFrame({
            "code": ["600000"], "name": ["浦发银行"], "market": ["sh"],
            "list_date": [LIST_DATE], "is_delisted": [0], "delist_date": [None],
        })


@pytest.fixture()
def config(tmp_path: Path) -> SyncConfig:
    cfg = SyncConfig(root=tmp_path / "akshare_data")
    cfg.ensure_dirs()
    return cfg


@pytest.fixture()
def syncer(config: SyncConfig) -> Syncer:
    store = Store(config.db_path)
    source = FakeSource()
    return Syncer(store, source, config)  # type: ignore[arg-type]


def test_infer_sec_type() -> None:
    # 同为 000001，沪市是指数、深市是平安银行
    assert infer_sec_type("sh000001") == "index"
    assert infer_sec_type("sz000001") == "stock"
    assert infer_sec_type("sz399001") == "index"
    assert infer_sec_type("sh600000") == "stock"
    assert infer_sec_type("bj920002") == "stock"


def test_reverse_cursor_progression(syncer: Syncer) -> None:
    """chunk=3 时，每次只往前补 3 个交易日，剩余天数逐次递减。"""
    syncer.ensure_calendar()
    syncer.store.upsert_symbol({
        "symbol": "sh000001", "code": "000001", "market": "sh",
        "sec_type": "index", "name": "上证指数", "list_date": LIST_DATE,
    })

    expect_remaining = [12, 9, 6, 3, 0]
    windows = []
    for i in range(5):
        result = syncer.sync_symbol("sh000001", chunk_days=3, cutoff="2026-11-20")
        windows.append(result["window"].split("~")[1])
        assert result["remaining"] == expect_remaining[i], f"第 {i+1} 次"

    # 窗口右端点严格递减：20261120 → 20261117 → … → 20261102
    rights = [w for w in windows]
    assert rights == ["2026-11-20", "2026-11-17", "2026-11-12", "2026-11-09", "2026-11-04"]

    row = syncer.store.get_symbol("sh000001")
    assert row["is_completed"] == 1
    assert row["remaining_days"] == 0
    assert row["cursor_date"] is None
    assert row["loaded_bars"] == len(TRADING_DAYS)
    assert row["daily_start"] == LIST_DATE
    assert row["daily_end"] == "2026-11-20"


def test_full_chunk_completes_in_one_run(syncer: Syncer) -> None:
    syncer.ensure_calendar()
    syncer.store.upsert_symbol({
        "symbol": "sh000001", "code": "000001", "market": "sh",
        "sec_type": "index", "list_date": LIST_DATE,
    })
    result = syncer.sync_symbol("sh000001", chunk_days=0, cutoff="2026-11-20")
    assert result["completed"] == 1
    assert result["written"] == len(TRADING_DAYS)
    assert result["remaining"] == 0


def test_rerun_is_idempotent(syncer: Syncer) -> None:
    """重复同步不应产生重复行，也不应把已完成状态改回去。"""
    syncer.ensure_calendar()
    syncer.store.upsert_symbol({
        "symbol": "sh000001", "code": "000001", "market": "sh",
        "sec_type": "index", "list_date": LIST_DATE,
    })
    syncer.sync_symbol("sh000001", chunk_days=0, cutoff="2026-11-20")
    first = syncer.store.bar_range("sh000001")

    again = syncer.sync_symbol("sh000001", chunk_days=0, cutoff="2026-11-20")
    second = syncer.store.bar_range("sh000001")

    assert first == second
    assert again["written"] == 0
    assert syncer.store.get_symbol("sh000001")["is_completed"] == 1


def test_new_trading_day_reopens_symbol(syncer: Syncer) -> None:
    """已完成的标的遇到新交易日会自动重开，只补新增的那一天。"""
    syncer.ensure_calendar()
    syncer.store.upsert_symbol({
        "symbol": "sh000001", "code": "000001", "market": "sh",
        "sec_type": "index", "list_date": LIST_DATE,
    })
    syncer.sync_symbol("sh000001", chunk_days=0, cutoff="2026-11-19")
    row = syncer.store.get_symbol("sh000001")
    assert row["daily_end"] == "2026-11-19"

    result = syncer.sync_symbol("sh000001", chunk_days=0, cutoff="2026-11-20")
    assert result["written"] == 1
    assert syncer.store.get_symbol("sh000001")["daily_end"] == "2026-11-20"

    # 交易日历里没有更晚的日期，再跑一次不会写入任何东西
    again = syncer.sync_symbol("sh000001", chunk_days=0, cutoff="2026-11-20")
    assert again["written"] == 0


def test_cutoff_excludes_intraday_bar(config: SyncConfig) -> None:
    """收盘前运行时，当天不计入可用日期，避免把半根 K 线落库。"""
    syncer = Syncer(Store(config.db_path), FakeSource(), config)  # type: ignore[arg-type]
    tz = ZoneInfo("Asia/Shanghai")

    morning = datetime(2026, 11, 20, 10, 0, tzinfo=tz)
    evening = datetime(2026, 11, 20, 16, 0, tzinfo=tz)

    assert syncer.cutoff_date(morning) == "2026-11-19"
    assert syncer.cutoff_date(evening) == "2026-11-20"


def test_delisted_symbol_completes(syncer: Syncer) -> None:
    """退市股的历史到退市日为止，游标仍应走完，不能卡在「未完成」。"""
    syncer.ensure_calendar()
    syncer.store.upsert_symbol({
        "symbol": "sh600001", "code": "600001", "market": "sh",
        "sec_type": "stock", "name": "邯郸钢铁", "list_date": LIST_DATE,
        "is_delisted": 1, "delist_date": "2026-11-06",
    })
    source = FakeSource(symbol="sh600001", stop="2026-11-06")
    syncer.source = source  # type: ignore[assignment]

    result = syncer.sync_symbol("sh600001", chunk_days=0, cutoff="2026-11-20")
    row = syncer.store.get_symbol("sh600001")
    assert result["completed"] == 1
    assert row["is_completed"] == 1
    assert row["is_delisted"] == 1
    assert row["daily_end"] == "2026-11-06"
    # 退市后没有数据，不应被当成「缺数据」反复重试
    assert row["status"] == "done"


def test_no_data_marks_status(syncer: Syncer) -> None:
    class Empty(FakeSource):
        def daily(self, symbol: str, sec_type: str) -> pd.DataFrame:
            from data.akshare.sources import DataSourceEmpty

            raise DataSourceEmpty("空")

    syncer.source = Empty()  # type: ignore[assignment]
    syncer.ensure_calendar()
    syncer.store.upsert_symbol({
        "symbol": "sh600002", "code": "600002", "market": "sh",
        "sec_type": "stock", "list_date": LIST_DATE,
    })
    result = syncer.sync_symbol("sh600002", chunk_days=0, cutoff="2026-11-20")
    assert result["status"] == "no_data"
    assert syncer.store.get_symbol("sh600002")["status"] == "no_data"


def _seed(syncer: Syncer, n: int) -> list[str]:
    """建 n 只票，并把它们补到倒数第二个交易日。"""
    symbols: list[str] = []
    for i in range(1, n + 1):
        sym = f"sz{i:06d}"
        symbols.append(sym)
        syncer.store.upsert_symbol({
            "symbol": sym, "code": sym[2:], "market": "sz",
            "sec_type": "stock", "list_date": LIST_DATE,
        })
        syncer.sync_symbol(sym, chunk_days=0, cutoff=TRADING_DAYS[-2])
    return symbols


def test_incremental_run_covers_every_symbol(syncer: Syncer) -> None:
    """全部补完之后，增量轮必须覆盖全表，不能被 max_symbols_per_run 截断。

    曾经的坑：``list_symbols`` 的排序是 ``is_completed, remaining_days DESC, id``，
    全部完成之后前两项都相同，就退化成按 id 升序；再用 max_symbols_per_run 截断，
    每轮取到的都是同一批 id 最小的票，排在后面的永远轮不到、daily_end 停在旧日期。
    """
    syncer.ensure_calendar()
    syncer.factor_refresh = False
    symbols = _seed(syncer, 12)
    syncer.config.max_symbols_per_run = 5

    before = syncer.source.requests
    report = syncer.run()

    assert report.total == len(symbols), "增量轮的分母应当是全表，不是 500"
    assert report.symbols == len(symbols), "增量轮不能被 max_symbols_per_run 截断"
    assert syncer.source.requests - before == len(symbols)
    for sym in symbols:
        assert syncer.store.get_symbol(sym)["daily_end"] == TRADING_DAYS[-1], sym


def test_backfill_run_still_capped(syncer: Syncer) -> None:
    """回补阶段仍按 max_symbols_per_run 限量，一轮不把全表啃完。"""
    syncer.ensure_calendar()
    syncer.factor_refresh = False
    for i in range(1, 13):
        sym = f"sz{i:06d}"
        syncer.store.upsert_symbol({
            "symbol": sym, "code": sym[2:], "market": "sz",
            "sec_type": "stock", "list_date": LIST_DATE,
        })
    syncer.config.max_symbols_per_run = 5

    report = syncer.run()

    assert report.total == 5, "回补轮应被 max_symbols_per_run 截断"
    assert report.symbols == 5


def test_up_to_date_symbol_skips_request(syncer: Syncer) -> None:
    """已经补到最新交易日的票，再同步一次不应再发请求。

    曾经的坑：全历史拉取写在「是否已最新」的判断之前，于是每轮增量都把
    5332 只的完整历史重新下一遍（单只约 2 秒，一轮 3 小时，99.9% 是白传）。
    """
    syncer.ensure_calendar()
    syncer.factor_refresh = False
    [sym] = _seed(syncer, 1)
    syncer.sync_symbol(sym, chunk_days=0)            # 先补到最新交易日
    assert syncer.store.get_symbol(sym)["daily_end"] == TRADING_DAYS[-1]

    before = syncer.source.requests
    result = syncer.sync_symbol(sym, chunk_days=0)

    assert result["written"] == 0
    assert syncer.source.requests == before, "已是最新就不该再请求"


def test_incremental_only_fetches_stale_symbols(syncer: Syncer) -> None:
    """一轮增量里，只有落后的那几只才发请求，已追平的一个都不碰。"""
    syncer.ensure_calendar()
    syncer.factor_refresh = False
    symbols = _seed(syncer, 3)                       # 全部到倒数第二个交易日
    syncer.config.max_symbols_per_run = 100

    before = syncer.source.requests
    report = syncer.run()

    # 三只都落后一天，所以这一轮三只都要拉：先确认基线
    assert syncer.source.requests - before == len(symbols)
    assert report.symbols == len(symbols)

    before = syncer.source.requests
    report = syncer.run()

    assert report.symbols == len(symbols), "仍然要逐只检查"
    assert syncer.source.requests == before, "都追平了，这一轮应当零请求"


def test_up_to_date_symbol_skips_request(syncer: Syncer) -> None:
    """已经补到最新交易日的票，再同步一次不应再发请求。

    曾经的坑：全历史拉取写在「是否已最新」的判断之前，于是每轮增量都把
    5332 只的完整历史重新下一遍（单只约 2 秒，一轮 3 小时，99.9% 是白传）。
    """
    syncer.ensure_calendar()
    syncer.factor_refresh = False
    [sym] = _seed(syncer, 1)
    syncer.sync_symbol(sym, chunk_days=0)            # 先补到最新交易日
    assert syncer.store.get_symbol(sym)["daily_end"] == TRADING_DAYS[-1]

    before = syncer.source.requests
    result = syncer.sync_symbol(sym, chunk_days=0)

    assert result["written"] == 0
    assert syncer.source.requests == before, "已是最新就不该再请求"


def test_incremental_only_fetches_stale_symbols(syncer: Syncer) -> None:
    """一轮增量里，只有落后的那几只才发请求，已追平的一个都不碰。"""
    syncer.ensure_calendar()
    syncer.factor_refresh = False
    symbols = _seed(syncer, 3)                       # 全部到倒数第二个交易日
    syncer.config.max_symbols_per_run = 100

    before = syncer.source.requests
    report = syncer.run()

    # 三只都落后一天，所以这一轮三只都要拉：先确认基线
    assert syncer.source.requests - before == len(symbols)
    assert report.symbols == len(symbols)

    before = syncer.source.requests
    report = syncer.run()

    assert report.symbols == len(symbols), "仍然要逐只检查"
    assert syncer.source.requests == before, "都追平了，这一轮应当零请求"


def test_up_to_date_touch_is_batched(syncer: Syncer) -> None:
    """已追平的票不能逐只写库，但 ``last_sync_at`` 必须仍然被刷新。

    逐只 ``update_symbol`` 是 5000+ 次事务，实测把一轮从 40 秒拖到 6 分半。
    现在由 ``run()`` 收集后一次提交，这里同时钉住两件事：不再逐只写、时间戳确实更新。
    """
    syncer.ensure_calendar()
    syncer.factor_refresh = False
    symbols = _seed(syncer, 5)
    for symbol in symbols:
        syncer.sync_symbol(symbol, chunk_days=0)          # 先补到最新交易日
        syncer.store.update_symbol(symbol, last_sync_at=None)
    syncer.config.max_symbols_per_run = 100

    writes: list[str] = []
    meta = syncer.store.meta
    real = meta.update_symbol

    def spy(symbol: str, **fields: object) -> None:
        writes.append(symbol)
        real(symbol, **fields)

    meta.update_symbol = spy  # type: ignore[method-assign]
    try:
        report = syncer.run()
    finally:
        meta.update_symbol = real  # type: ignore[method-assign]

    assert report.bars_written == 0
    assert writes == [], f"已追平的票不应逐只写库：{writes}"
    for symbol in symbols:
        assert syncer.store.get_symbol(symbol)["last_sync_at"], symbol
