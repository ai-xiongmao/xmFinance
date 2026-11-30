"""统一门面：一个对象搞定通达信本地数据的读取。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from data.tdx import adjust as adjust_mod
from data.tdx.block import BlockReader
from data.tdx.config import TdxPaths
from data.tdx import native
from data.tdx.constants import (
    ADJUST_NONE,
    DAY_DTYPE,
    DAY_RECORD_SIZE,
    FREQ_DAY,
    MARKETS,
    MARKET_LABELS,
)
from data.tdx.daily import DailyReader, slice_frame
from data.tdx.daily import resample as resample_daily
from data.tdx.exceptions import DataFileMissing
from data.tdx.gbbq import GbbqReader
from data.tdx.minute import MinuteReader
from data.tdx.security import SecurityMaster, TYPE_LABELS, classify
from data.tdx.storage import DiskCache
from data.tdx.symbols import Symbol, parse_symbol

DateLike = str | date | datetime | pd.Timestamp | None

SNAPSHOT_TTL_SECONDS = 60
SNAPSHOT_DISK_TTL_SECONDS = 300
SNAPSHOT_CACHE_KEY = "lday-tail-v1"


class TdxClient:
    """通达信本地数据读取门面。

    Example:
        >>> client = TdxClient()                       # 默认 D:\\Software\\tongdaxin
        >>> df = client.kline("600000", freq="day")[0]
        >>> client.kline("600000", adjust="qfq")[0].tail()
    """

    def __init__(
        self,
        tdx_dir: str | Path | None = None,
        cache_dir: str | Path | None = None,
        use_cache: bool = True,
    ) -> None:
        self.paths = TdxPaths.resolve(tdx_dir)
        self.cache = DiskCache(cache_dir, enabled=use_cache)
        # 缓存目录绝不能落在通达信安装目录内（该目录只读）
        if self.cache.directory.resolve().is_relative_to(self.paths.root):
            raise ValueError(
                f"缓存目录不能位于通达信安装目录内: {self.cache.directory}"
            )
        self.daily = DailyReader(self.paths)
        self.minute = MinuteReader(self.paths)
        self.master = SecurityMaster(self.paths)
        self.block_reader = BlockReader(self.paths, master=self.master)
        self.gbbq = GbbqReader(self.paths, cache=self.cache)

        self._snapshot: list[dict[str, object]] | None = None
        self._snapshot_at: float = 0.0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # 代码解析
    # ------------------------------------------------------------------ #
    def resolve(self, raw: str, market: str | None = None) -> Symbol:
        """解析代码；按规则推断市场失败时用证券主表兜底。"""
        symbol = parse_symbol(raw, market)
        if self.paths.daily_file(symbol.market, symbol.code) is not None:
            return symbol

        master = self.master.frame()
        candidates = master[(master["code"] == symbol.code) & (master["market"] != symbol.market)]
        if len(candidates) == 1:
            row = candidates.iloc[0]
            return Symbol(market=str(row["market"]), code=str(row["code"]))
        return symbol

    # ------------------------------------------------------------------ #
    # K 线
    # ------------------------------------------------------------------ #
    def kline(
        self,
        raw_symbol: str,
        freq: str = FREQ_DAY,
        start: DateLike = None,
        end: DateLike = None,
        limit: int | None = None,
        adjust: str = ADJUST_NONE,
        market: str | None = None,
    ) -> tuple[pd.DataFrame, dict[str, object]]:
        """读取 K 线（日/周/月/季/年），支持前复权与后复权。

        Returns:
            ``(DataFrame, 元信息 dict)``
        """
        symbol = self.resolve(raw_symbol, market)

        # 复权必须基于全量历史（复权因子是逐根累乘的），重采样也要先有完整日线，
        # 因此这两种情况先读全量，最后再裁剪区间。
        needs_full = freq != FREQ_DAY or adjust != ADJUST_NONE
        if needs_full:
            frame = self.daily.read(symbol)
        else:
            frame = self.daily.read(symbol, start=start, end=end, limit=limit)

        events = pd.DataFrame()
        if adjust != ADJUST_NONE:
            try:
                events = self.gbbq.xdxr(symbol)
            except DataFileMissing:
                events = pd.DataFrame()
            frame = adjust_mod.adjust(frame, events, adjust)

        if freq != FREQ_DAY:
            frame = resample_daily(frame, freq)

        if needs_full:
            frame = slice_frame(frame, start, end, limit)

        actual_market = frame.attrs.get("market", symbol.market)
        meta = {
            "symbol": frame.attrs.get("symbol", str(symbol)),
            "code": symbol.code,
            "market": actual_market,
            "market_label": MARKET_LABELS.get(actual_market),
            "freq": freq,
            "adjust": adjust,
            "count": int(len(frame)),
            "start": frame["datetime"].iloc[0].isoformat() if not frame.empty else None,
            "end": frame["datetime"].iloc[-1].isoformat() if not frame.empty else None,
            "adjust_events": int(len(events)) if adjust != ADJUST_NONE else 0,
        }
        return frame.reset_index(drop=True), meta

    def minute_bars(
        self,
        raw_symbol: str,
        freq: int = 1,
        start: DateLike = None,
        end: DateLike = None,
        limit: int | None = None,
        market: str | None = None,
    ) -> tuple[pd.DataFrame, dict[str, object]]:
        """读取 1 分钟 / 5 分钟线。"""
        symbol = self.resolve(raw_symbol, market)
        frame = self.minute.read(symbol, freq=freq, start=start, end=end, limit=limit)
        actual_market = frame.attrs.get("market", symbol.market)
        meta = {
            "symbol": frame.attrs.get("symbol", str(symbol)),
            "code": symbol.code,
            "market": actual_market,
            "freq": f"{freq}min",
            "count": int(len(frame)),
            "start": frame["datetime"].iloc[0].isoformat() if not frame.empty else None,
            "end": frame["datetime"].iloc[-1].isoformat() if not frame.empty else None,
        }
        return frame, meta

    # ------------------------------------------------------------------ #
    # 证券主表
    # ------------------------------------------------------------------ #
    def securities(
        self,
        keyword: str | None = None,
        market: str | None = None,
        sec_type: str | None = None,
        only_local: bool = False,
        limit: int | None = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, object]], int]:
        """搜索证券。返回 ``(记录列表, 命中总数)``。"""
        frame, total = self.master.search(
            keyword=keyword,
            market=market,
            sec_type=sec_type,
            only_local=only_local,
            limit=limit,
            offset=offset,
        )
        columns = ["symbol", "code", "market", "market_label", "name", "pinyin",
                   "type", "type_label", "has_day", "has_min1", "has_min5"]
        records = frame[columns].to_dict("records")
        return records, total

    def security(self, raw_symbol: str, market: str | None = None) -> dict[str, object]:
        """单只证券详情（含数据覆盖区间）。"""
        symbol = self.resolve(raw_symbol, market)
        record = self.master.get(symbol)

        days = 0
        first_day = last_day = None
        try:
            arr_meta = self._day_range(symbol)
            days, first_day, last_day = arr_meta
        except DataFileMissing:
            pass

        record.update(
            {
                "day_records": days,
                "first_day": first_day,
                "last_day": last_day,
                "has_min1": self.minute.has_data(symbol, 1),
                "has_min5": self.minute.has_data(symbol, 5),
            }
        )
        return record

    def _day_range(self, symbol: Symbol) -> tuple[int, str | None, str | None]:
        frame = self.daily.read(symbol)
        if frame.empty:
            return 0, None, None
        first = frame["datetime"].iloc[0]
        last = frame["datetime"].iloc[-1]
        return int(len(frame)), first.date().isoformat(), last.date().isoformat()

    # ------------------------------------------------------------------ #
    # 板块
    # ------------------------------------------------------------------ #
    def blocks(self, source: str | None = None) -> list[dict[str, object]]:
        return [block.to_dict() for block in self.block_reader.blocks(source=source)]

    def block_members(self, name: str, source: str | None = None) -> tuple[dict[str, object], list[dict[str, object]]]:
        block = self.block_reader.find(name, source=source)
        frame = self.block_reader.members(name, source=source)
        return block.to_dict(), frame.to_dict("records")

    # ------------------------------------------------------------------ #
    # 除权除息
    # ------------------------------------------------------------------ #
    def xdxr(self, raw_symbol: str, market: str | None = None) -> list[dict[str, object]]:
        symbol = self.resolve(raw_symbol, market)
        frame = self.gbbq.xdxr(symbol)
        if frame.empty:
            return []
        output = frame[["datetime", "dividend", "songzhuan", "peigu", "peigujia"]].copy()
        output["date"] = output["datetime"].dt.strftime("%Y-%m-%d")
        output["dividend_per_10"] = (output["dividend"] * 10).round(4)
        output = output.drop(columns=["datetime"])
        columns = ["date", "dividend", "dividend_per_10", "songzhuan", "peigu", "peigujia"]
        return output[columns].to_dict("records")

    # ------------------------------------------------------------------ #
    # 快照
    # ------------------------------------------------------------------ #
    def snapshot(
        self,
        market: str | None = None,
        sec_type: str | None = None,
        limit: int | None = None,
        max_workers: int = 8,
        ttl: int = SNAPSHOT_DISK_TTL_SECONDS,
        force: bool = False,
    ) -> list[dict[str, object]]:
        """全市场最新一根日线快照（尾读 2 条记录）。

        全市场约 1.2 万个文件，磁盘冷读约 8 秒，因此做了两级缓存：
        进程内 60 秒 + 项目内磁盘缓存（默认 5 分钟，``ttl=0`` 可关闭）。
        """
        import time

        with self._lock:
            expired = time.time() - self._snapshot_at > SNAPSHOT_TTL_SECONDS
            if force or self._snapshot is None or expired:
                payload = None
                if not force and ttl > 0:
                    payload = self.cache.get("snapshot", SNAPSHOT_CACHE_KEY)
                if isinstance(payload, dict) and time.time() - payload.get("at", 0) <= ttl:
                    self._snapshot = payload["rows"]
                else:
                    self._snapshot = self._build_snapshot(max_workers=max_workers)
                    if ttl > 0:
                        self.cache.put(
                            "snapshot", SNAPSHOT_CACHE_KEY,
                            {"at": time.time(), "rows": self._snapshot},
                        )
                self._snapshot_at = time.time()
            rows = self._snapshot

        result = rows
        if market:
            result = [r for r in result if r["market"] == market.lower()]
        if sec_type:
            result = [r for r in result if r["type"] == sec_type]
        if limit:
            result = result[:limit]
        return result

    def _build_snapshot(self, max_workers: int = 16) -> list[dict[str, object]]:
        """遍历各市场 lday 目录，尾读每只证券最后两根日线。

        直接基于目录清单（而不是证券主表）组织任务，避免重复的路径探测与 stat 调用。
        """
        import os

        master = self.master.frame()
        meta = {
            (str(row.market), str(row.code)): (str(row.name), str(row.type))
            for row in master.itertuples(index=False)
        }

        tasks: list[tuple[str, str, str]] = []
        for market in MARKETS:
            directory = self.paths.lday(market)
            if not directory.is_dir():
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if len(name) != 12 or not name.endswith(".day"):
                        continue
                    tasks.append((market, name[2:8], entry.path))

        def worker(item: tuple[str, str, str]) -> dict[str, object] | None:
            market, code, path = item
            try:
                arr = native.read_records(
                    path, DAY_DTYPE, DAY_RECORD_SIZE, limit=2, tail=True, paths=self.paths
                )
            except Exception:  # noqa: BLE001 - 单只证券异常不影响整体
                return None
            if arr.size == 0:
                return None
            last = arr[-1]
            prev = arr[-2] if arr.size > 1 else last
            raw_date = int(last["date"])
            close = round(float(last["close"]) / 100.0, 3)
            prev_close = round(float(prev["close"]) / 100.0, 3)
            found = meta.get((market, code))
            if found:
                name, sec_type = found
            else:
                # 已退市/未在证券主表中的品种：仍按代码规则给出类型
                name, sec_type = "", classify(market, code)
            return {
                "symbol": f"{market}{code}",
                "code": code,
                "market": market,
                "market_label": MARKET_LABELS.get(market, market),
                "name": name,
                "type": sec_type,
                "type_label": TYPE_LABELS.get(sec_type, "其他"),
                "datetime": datetime(raw_date // 10000, raw_date // 100 % 100, raw_date % 100),
                "open": round(float(last["open"]) / 100.0, 3),
                "high": round(float(last["high"]) / 100.0, 3),
                "low": round(float(last["low"]) / 100.0, 3),
                "close": close,
                "amount": round(float(last["amount"]), 2),
                "volume": int(last["volume"]),
                "prev_close": prev_close,
                "change": round(close - prev_close, 3),
                "change_pct": round((close / prev_close - 1) * 100, 4) if prev_close else None,
            }

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            rows = [item for item in pool.map(worker, tasks) if item]
        rows.sort(key=lambda r: (r["market"], r["code"]))
        return rows

    # ------------------------------------------------------------------ #
    # 健康检查
    # ------------------------------------------------------------------ #
    def health(self) -> dict[str, object]:
        master, _ = self.master.search(limit=None)
        counts: dict[str, dict[str, int]] = {}
        for market in MARKETS:
            subset = master[master["market"] == market]
            counts[market] = {
                "securities": int(len(subset)),
                "with_day": int(subset["has_day"].sum()),
                "with_min1": int(subset["has_min1"].sum()),
                "with_min5": int(subset["has_min5"].sum()),
            }

        latest_day = None
        try:
            probe = self.daily.latest(Symbol(market="sh", code="000001"))
            if probe:
                latest_day = probe["datetime"].date().isoformat()
        except DataFileMissing:
            latest_day = None

        gbbq_path = self.paths.hq_cache / "gbbq"
        return {
            "status": "ok",
            "tdx": self.paths.status(),
            "markets": counts,
            "latest_trade_day": latest_day,
            "gbbq": {
                "exists": gbbq_path.is_file(),
                "size": gbbq_path.stat().st_size if gbbq_path.is_file() else 0,
            },
            "blocks": len(self.block_reader.blocks()),
        }
