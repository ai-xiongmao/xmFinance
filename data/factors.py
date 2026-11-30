"""后复权因子（``adj_factor`` / ``hfq_close``）回填。

定义
----
``adj_factor`` 是 ``(symbol, trade_date)`` 上的**后复权乘数**，满足::

    hfq_close = close × adj_factor

最早一根 K 线的乘数为 1，之后每遇到一次除权除息就按理论除权价上调：

.. math::

    r = \\frac{P_{prev}}{P_{ex}},\\quad
    P_{ex} = \\frac{P_{prev} - d + p \\cdot pj}{1 + s + p}

数据来源（按优先级）
--------------------
1. **新浪 ``hfq-factor``**（主源）。日线行情本身就来自新浪（``stock_zh_a_hist_sina``），
   因子与价格同源，``close × factor`` 实测能还原新浪后复权序列（最大相对误差 4e-4，
   即其两位小数舍入的量级）。接口只返回几十个事件点，载荷极小。
2. **通达信 gbbq**（兜底）。新浪取不到时（网络故障、极少数缺失代码）用本地
   股本变迁文件按公式推导，见 :mod:`data.tdx.adjust`。离线、可复现，覆盖北交所早期。
3. **flat**（保底）。两边都拿不到时记为乘数恒为 1，并在 ``adj_symbol.note`` 里留痕。

关于股改
--------
2005-2006 年股权分置改革的「10 送 3」对价，交易所复牌时**不做除权处理**，
但流通股东的持股数确实多了 30%，财富当天跳增。通达信 gbbq 与新浪因子都把它记为
一次除权事件（乘数 ×1.3），这是**正确**的口径；东方财富的后复权序列漏掉了这类
事件（浦发银行 2026 年乘数 10.32 对 17.39），用它做长周期回测会低估早期收益。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

from data.store import Store

logger = logging.getLogger("data.factors")

SINA_MIN_INTERVAL = 0.25     # 两次请求的最小间隔（秒），全局节流
FETCH_RETRIES = 3
RETRY_BACKOFF = 3.0
ABORT_AFTER_FAILS = 12       # 连续失败这么多次就停手，多半是被限流了


# --------------------------------------------------------------------------- #
# 因子阶梯函数
# --------------------------------------------------------------------------- #
def apply_points(dates: Sequence[str], points: Sequence[tuple[str, float]]) -> np.ndarray:
    """把「除权日 → 乘数」的阶梯函数套到一组交易日上。

    ``dates`` 与 ``points`` 的日期都是 ``YYYY-MM-DD`` 字符串，字典序即时间序，
    因此可以直接用 ``searchsorted``（比逐行 merge 快两个数量级）。
    """
    length = len(dates)
    if length == 0:
        return np.empty(0, dtype="float64")
    if not points:
        return np.ones(length, dtype="float64")

    ex_dates = np.array([d for d, _ in points])
    factors = np.array([f for _, f in points], dtype="float64")
    order = np.argsort(ex_dates)
    ex_dates, factors = ex_dates[order], factors[order]

    idx = np.searchsorted(ex_dates, np.array(dates), side="right") - 1
    out = np.ones(length, dtype="float64")
    hit = idx >= 0
    out[hit] = factors[idx[hit]]
    return out


# --------------------------------------------------------------------------- #
# 数据源
# --------------------------------------------------------------------------- #
def sina_points(symbol: str) -> list[tuple[str, float]]:
    """新浪后复权因子事件点。失败会抛异常，由调用方决定降级。"""
    import akshare as ak

    frame = ak.stock_zh_a_hist_sina(
        symbol=symbol, start_date="19901219", end_date="20351231", adjust="hfq-factor"
    )
    if frame is None or frame.empty:
        return []

    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    # 新浪会返回一条 1900-01-01 的占位行（因子 1.0），过期数据点也没有意义
    frame = frame[frame["date"] > pd.Timestamp("1990-01-01")]
    frame["factor"] = pd.to_numeric(frame.get("hfq_factor"), errors="coerce")
    frame = frame.dropna(subset=["date", "factor"])
    frame = frame[frame["factor"] > 0]
    frame = frame.sort_values("date").drop_duplicates(subset=["date"], keep="last")

    return [
        (d.strftime("%Y-%m-%d"), float(f))
        for d, f in zip(frame["date"], frame["factor"])
    ]


def gbbq_points(store: Store, symbol: str) -> list[tuple[str, float]]:
    """用通达信 gbbq 事件按理论除权价公式推导因子点（离线兜底）。"""
    from data.tdx.adjust import event_ratios
    from data.tdx.config import TdxPaths
    from data.tdx.gbbq import GbbqReader
    from data.tdx.storage import DiskCache

    dates, closes = store.meta.bar_dates_and_close(symbol)
    if not dates:
        return []

    reader = _gbbq_reader()
    events = reader.events()
    picked = events[(events["market"] == symbol[:2]) & (events["code"] == symbol[2:])]
    if picked.empty:
        return []

    frame = pd.DataFrame({
        "datetime": pd.to_datetime(dates),
        "close": pd.to_numeric(pd.Series(closes), errors="coerce"),
    })
    ratios = event_ratios(frame, picked)
    if not ratios:
        return []

    points: list[tuple[str, float]] = []
    cumulative = 1.0
    for pos, ratio in sorted(ratios, key=lambda item: item[0]):
        cumulative *= float(ratio)
        date = dates[pos]
        if points and points[-1][0] == date:
            points[-1] = (date, cumulative)
        else:
            points.append((date, cumulative))
    return points


_GBBQ = None
_GBBQ_LOCK = threading.Lock()


def _gbbq_reader():
    """GbbqReader 依赖磁盘缓存，进程内复用一份即可（首次解析约 1 秒）。"""
    global _GBBQ
    with _GBBQ_LOCK:
        if _GBBQ is None:
            from data.tdx.config import TdxPaths
            from data.tdx.gbbq import GbbqReader
            from data.tdx.storage import DiskCache
            from pathlib import Path

            cache_root = Path.cwd() / ".cache"
            _GBBQ = GbbqReader(TdxPaths.resolve(), DiskCache(cache_root))
    return _GBBQ


class _Pacer:
    """全局节流：并发线程共用，保证任意两次请求间隔不小于 ``interval``。"""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next:
                delay = self._next - now
            else:
                delay = 0.0
            self._next = max(now, self._next) + self.interval
        if delay > 0:
            time.sleep(delay)


@dataclass
class FetchReport:
    fetched: int = 0
    skipped: int = 0
    sina: int = 0
    gbbq: int = 0
    flat: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    aborted: str | None = None
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {
            "fetched": self.fetched,
            "skipped": self.skipped,
            "sina": self.sina,
            "gbbq": self.gbbq,
            "flat": self.flat,
            "failed": len(self.failed),
            "aborted": self.aborted,
            "seconds": round(self.seconds, 1),
        }


def _resolve_symbol(store: Store, symbol: str) -> tuple[list[tuple[str, float]], str, str | None]:
    """取一只票的因子点：新浪 → gbbq → flat。返回 (points, source, note)。"""
    last_error = ""
    for attempt in range(1, FETCH_RETRIES + 1):
        try:
            points = sina_points(symbol)
            if points:
                return points, "sina", None
            last_error = "新浪返回空"
            break
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"[:160]
            if attempt < FETCH_RETRIES:
                time.sleep(RETRY_BACKOFF * attempt)

    try:
        points = gbbq_points(store, symbol)
        if points:
            return points, "gbbq", last_error or None
    except Exception as exc:  # noqa: BLE001
        last_error = f"{last_error} | gbbq: {type(exc).__name__}: {exc}"[:200]

    dates, _ = store.meta.bar_dates_and_close(symbol)
    if dates:
        return [(dates[0], 1.0)], "flat", last_error or "无可用事件"
    return [], "flat", last_error or "无日线数据"


def fetch_factors(
    store: Store,
    symbols: Iterable[str] | None = None,
    *,
    workers: int = 3,
    interval: float = SINA_MIN_INTERVAL,
    force: bool = False,
    progress=None,
) -> FetchReport:
    """第一阶段：把因子事件点取回并落库（``adj_event`` / ``adj_symbol``）。

    已取过的票默认跳过，因此中断后重跑只补缺的部分。
    """
    todo = list(symbols if symbols is not None else store.meta.existing_symbols())
    if not force:
        done = set(store.meta.adj_symbols())
        todo = [s for s in todo if s not in done]

    report = FetchReport()
    if not todo:
        return report

    pacer = _Pacer(interval)
    started = time.time()
    lock = threading.Lock()

    def task(symbol: str) -> tuple[str, list[tuple[str, float]], str, str | None]:
        pacer.wait()
        return (symbol, *_resolve_symbol(store, symbol))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(task, s): s for s in todo}
        for i, future in enumerate(as_completed(futures), start=1):
            symbol = futures[future]
            try:
                name, points, source, note = future.result()
            except Exception as exc:  # noqa: BLE001
                with lock:
                    report.failed.append((symbol, f"{type(exc).__name__}: {exc}"[:160]))
                continue

            try:
                store.meta.replace_adj_points(name, points, source, note)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    report.failed.append((name, f"写因子失败: {exc}"[:160]))
                continue

            with lock:
                report.fetched += 1
                setattr(report, source, getattr(report, source, 0) + 1)
                elapsed = time.time() - started
                rate = report.fetched / elapsed if elapsed else 0
                if progress and (i % 100 == 0 or i == len(todo)):
                    eta = (len(todo) - i) / rate / 60 if rate else 0
                    progress(f"  {i}/{len(todo)} 已取 {report.fetched} 只（{rate:.1f}/s，"
                             f"剩余约 {eta:.0f} 分钟）")
                if len(report.failed) >= ABORT_AFTER_FAILS:
                    report.aborted = (
                        f"连续失败 {len(report.failed)} 次，疑似被限流；"
                        "已取的因子不会丢，稍后重跑会从断点继续"
                    )
                    for pending in futures:
                        pending.cancel()
                    break

    report.seconds = time.time() - started
    return report


# --------------------------------------------------------------------------- #
# 回写日线表
# --------------------------------------------------------------------------- #
@dataclass
class WriteReport:
    symbols: int = 0
    rows: int = 0
    skipped: int = 0
    empty: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {
            "symbols": self.symbols,
            "rows": self.rows,
            "skipped": self.skipped,
            "flat_symbols": self.empty,
            "seconds": round(self.seconds, 1),
        }


def write_factors(store: Store, symbols: Iterable[str] | None = None,
                  *, progress=None, decimals: int = 3) -> WriteReport:
    """第二阶段：把因子套到日线上，回写 ``adj_factor`` / ``hfq_close``。"""
    todo = list(symbols if symbols is not None else store.meta.adj_symbols(need_write=True))
    report = WriteReport()
    started = time.time()

    for i, symbol in enumerate(todo, start=1):
        points = store.meta.adj_points(symbol)
        dates, closes = store.meta.bar_dates_and_close(symbol)
        if not dates:
            report.skipped += 1
            continue

        factors = apply_points(dates, points)
        rows: list[tuple[float | None, float | None, str, str]] = []
        for date, close, factor in zip(dates, closes, factors):
            value = float(factor)
            if close is None:
                rows.append((value, None, symbol, date))
            else:
                rows.append((value, round(float(close) * value, decimals), symbol, date))

        written = store.meta.update_bar_factors(symbol, rows)
        report.symbols += 1
        report.rows += written
        if not points or (len(points) == 1 and points[0][1] == 1.0):
            report.empty += 1
        if progress and (i % 200 == 0 or i == len(todo)):
            elapsed = time.time() - started
            rate = report.rows / elapsed if elapsed else 0
            progress(f"  {i}/{len(todo)} 已写 {report.rows:,} 行（{rate:,.0f} 行/秒）")

    report.seconds = time.time() - started
    return report


# --------------------------------------------------------------------------- #
# 增量：同步一只票之后补齐因子
# --------------------------------------------------------------------------- #
def _has_new_event(symbol: str, after: str) -> bool:
    """gbbq 里是否出现了比 ``after`` 更晚的除权事件。

    本地文件判断，不发请求——绝大多数日子答案都是「没有」，
    只有真的刚除权过才去新浪重取一次因子点。
    """
    try:
        events = _gbbq_reader().events()
    except Exception:  # noqa: BLE001 - 没装通达信时文件不存在，交给上层重取
        return False
    picked = events[(events["market"] == symbol[:2]) & (events["code"] == symbol[2:])]
    if picked.empty:
        return False
    return bool((picked["datetime"].dt.strftime("%Y-%m-%d") > after).any())


def refresh_symbol(store: Store, symbol: str) -> dict | None:
    """同步写库后调用：必要时重取因子点，并把因子套到该标的全部日线。

    返回 ``{"source": ..., "points": ...}``；跳过时返回 ``None``。
    任何异常都不该让同步失败——因子缺失只是数据不完整，不该挡住行情落库。
    """
    if store.backend != "sqlite":
        return None

    dates, _ = store.meta.bar_dates_and_close(symbol)
    if not dates:
        return None

    points = store.meta.adj_points(symbol)
    need_fetch = not points or _has_new_event(symbol, points[-1][0])
    if need_fetch:
        points, source, note = _resolve_symbol(store, symbol)
        store.meta.replace_adj_points(symbol, points, source, note)
    else:
        source = "kept"

    write_factors(store, [symbol])
    return {"source": source, "points": len(points)}


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def verify_factors(store: Store, sample: int = 20, seed: int = 20261129) -> dict:
    """抽若干票，用新浪后复权序列反查回填结果。

    ``hfq_close`` 与新浪自带的 hfq 收盘价逐日比对（新浪只有两位小数，
    因此误差量级就是 0.005/价格）。同时把 ``adj_factor`` 与 gbbq 公式结果对照，
    用来发现两套数据源之间的口径差异。
    """
    import akshare as ak

    symbols = store.meta.adj_symbols()
    if not symbols:
        return {"checked": 0, "worst": [], "sina_missing": 0}

    rng = np.random.default_rng(seed)
    picked = list(rng.choice(symbols, size=min(sample, len(symbols)), replace=False))

    worst: list[dict] = []
    missing = 0
    for symbol in picked:
        frame = store.bars(symbol)
        if frame is None or frame.empty:
            continue
        if "adj_factor" not in frame.columns:
            continue
        try:
            vendor = ak.stock_zh_a_hist_sina(
                symbol=symbol, start_date="19901219", end_date="20351231", adjust="hfq"
            )
        except Exception:  # noqa: BLE001
            missing += 1
            continue
        if vendor is None or vendor.empty:
            missing += 1
            continue

        vendor = vendor.copy()
        vendor["trade_date"] = pd.to_datetime(vendor["date"]).dt.strftime("%Y-%m-%d")
        vendor["close_hfq"] = pd.to_numeric(vendor["close"], errors="coerce")
        merged = frame[["trade_date", "close", "adj_factor", "hfq_close"]].merge(
            vendor[["trade_date", "close_hfq"]], on="trade_date", how="inner"
        ).dropna(subset=["hfq_close", "close_hfq"])
        if merged.empty:
            missing += 1
            continue

        error = (merged["hfq_close"] / merged["close_hfq"] - 1).abs()
        gbbq = gbbq_points(store, symbol)
        if gbbq:
            local = apply_points(list(merged["trade_date"]), gbbq)
            deviation = float(np.abs(local / merged["adj_factor"].to_numpy("float64") - 1).max())
        else:
            deviation = None

        worst.append({
            "symbol": symbol,
            "rows": int(len(merged)),
            "max_error": float(error.max()),
            "median_error": float(error.median()),
            "vs_gbbq": deviation,
        })

    worst.sort(key=lambda item: item["max_error"], reverse=True)
    return {"checked": len(worst), "worst": worst[:10], "sina_missing": missing}
