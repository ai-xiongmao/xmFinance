"""基于真实通达信目录的集成测试（目录不存在时自动跳过）。"""

from __future__ import annotations

import pandas as pd
import pytest

from tests.conftest import requires_tdx
from data.tdx.exceptions import DataFileMissing, SymbolError
from data.tdx.symbols import Symbol

pytestmark = requires_tdx

SAMPLE = "600000"  # 浦发银行，历史足够长且多次除权


def test_daily_read(client) -> None:
    frame, meta = client.kline(SAMPLE, limit=10)
    assert len(frame) == 10
    assert meta["symbol"] == "sh600000"
    assert list(frame.columns) == ["datetime", "open", "high", "low", "close", "amount", "volume"]
    assert frame["datetime"].is_monotonic_increasing
    assert (frame[["open", "high", "low", "close"]] > 0).all().all()
    assert (frame["high"] >= frame["low"]).all()


def test_daily_full_history(client) -> None:
    frame, meta = client.kline(SAMPLE)
    assert meta["count"] > 5000
    assert frame["datetime"].iloc[0] < pd.Timestamp("2001-01-01")


def test_date_range(client) -> None:
    frame, _ = client.kline(SAMPLE, start="2024-01-01", end="2024-01-31")
    assert not frame.empty
    assert frame["datetime"].min() >= pd.Timestamp("2024-01-01")
    assert frame["datetime"].max() <= pd.Timestamp("2024-01-31")


def test_minute(client) -> None:
    one, meta1 = client.minute_bars(SAMPLE, freq=1, limit=5)
    five, meta5 = client.minute_bars(SAMPLE, freq=5, limit=5)
    assert meta1["freq"] == "1min" and len(one) == 5
    assert meta5["freq"] == "5min" and len(five) == 5
    assert one["datetime"].is_monotonic_increasing


def test_resample_week_month(client) -> None:
    week, _ = client.kline(SAMPLE, freq="week", limit=20)
    month, _ = client.kline(SAMPLE, freq="month", limit=12)
    assert len(week) == 20
    assert len(month) == 12
    # 周线的最后一根应与日线最后一根收盘一致
    day, _ = client.kline(SAMPLE, limit=1)
    assert week["close"].iloc[-1] == day["close"].iloc[-1]


def test_xdxr(client) -> None:
    items = client.xdxr(SAMPLE)
    assert len(items) > 10
    latest = items[-1]
    assert {"date", "dividend", "songzhuan", "peigu", "peigujia"} <= set(latest)
    assert latest["dividend"] >= 0


def test_adjust_invariants(client) -> None:
    raw, _ = client.kline(SAMPLE)
    qfq, meta = client.kline(SAMPLE, adjust="qfq")
    hfq, _ = client.kline(SAMPLE, adjust="hfq")

    assert meta["adjust_events"] > 10
    # 前复权：最新价保持真实价格不变
    assert qfq["close"].iloc[-1] == pytest.approx(raw["close"].iloc[-1], abs=1e-6)
    # 后复权：最早价保持真实价格不变
    assert hfq["close"].iloc[0] == pytest.approx(raw["close"].iloc[0], abs=1e-6)
    # 前复权历史价格低于原始价，后复权历史价格高于原始价
    assert qfq["close"].iloc[0] < raw["close"].iloc[0]
    assert hfq["close"].iloc[-1] > raw["close"].iloc[-1]
    # 前复权与后复权只差一个常数因子，二者比值应恒定
    ratio = (hfq["close"] / qfq["close"]).dropna()
    assert ratio.std() / ratio.mean() < 1e-3

    # 复权的意义：除权日的原始跌幅被抹平，前复权收益率不再出现跳空
    raw_ret = raw["close"].pct_change()
    qfq_ret = qfq["close"].pct_change()
    ex_idx = raw_ret.idxmin()
    assert raw_ret.loc[ex_idx] < -0.2
    assert qfq_ret.loc[ex_idx] > -0.1


def test_index(client) -> None:
    frame, meta = client.kline("sh000001", limit=5)
    assert meta["symbol"] == "sh000001"
    assert not frame.empty


def test_securities_search(client) -> None:
    records, total = client.securities(keyword="浦发", limit=10)
    assert total >= 1
    names = [r["name"] for r in records]
    assert any("浦发" in name for name in names)

    records, _ = client.securities(keyword="PFYH", limit=5)
    assert any(r["symbol"] == "sh600000" for r in records)


def test_security_detail(client) -> None:
    detail = client.security("sh600000")
    assert detail["name"] == "浦发银行"
    assert detail["day_records"] > 5000
    assert detail["first_day"] < "2001-01-01"


def test_blocks(client) -> None:
    blocks = client.blocks()
    assert len(blocks) > 100
    assert any(b["source"] == "custom" for b in blocks)

    info, members = client.block_members("融资融券")
    assert info["count"] > 100
    assert members and members[0]["symbol"].startswith(("sh", "sz", "bj"))


def test_snapshot_small(client) -> None:
    rows = client.snapshot(market="bj", limit=5)
    assert len(rows) == 5
    assert {"symbol", "close", "prev_close", "change_pct"} <= set(rows[0])


def test_missing_symbol_raises(client) -> None:
    with pytest.raises(DataFileMissing):
        client.kline("sz009999")  # 不存在的代码，各市场回退后仍无文件


def test_market_fallback(client) -> None:
    # 显式指定错误市场时，读取器会按其它市场回退
    frame, meta = client.kline("sh600000", market="bj", limit=2)
    assert meta["symbol"] == "sh600000"
    assert len(frame) == 2


def test_invalid_symbol(client) -> None:
    with pytest.raises(SymbolError):
        client.kline("abc")


def test_paths_readonly(client) -> None:
    path = client.paths.daily_file("sh", "600000")
    assert path is not None
    with pytest.raises(PermissionError):
        client.paths.open_binary(path, "wb")
    with pytest.raises(PermissionError):
        client.paths.open_binary("C:/Windows/win.ini", "rb")


def test_block_parsing_counts(client) -> None:
    # 板块成员不应重复
    _, members = client.block_members("沪深300")
    symbols = [m["symbol"] for m in members]
    assert len(symbols) == len(set(symbols))
