"""AKShare 数据源封装。

这一层只做三件事，把「接口会变、会被限流」的麻烦挡住：

1. **接口名适配**：AKShare 1.20.x 起大量接口改名（``tool_trade_date_hist_sina``
   → ``calendar_trade_date_hist_sina``、``index_zh_a_hist`` → ``index_zh_hist_em``、
   ``stock_zh_a_hist`` → ``stock_zh_a_hist_em``、``stock_zh_a_daily`` →
   ``stock_zh_a_hist_sina``……）。这里按候选名依次探测，任一个存在即可用，
   不会因为升级到某个小版本就整体崩掉。

2. **限速**：每次真正发起请求前都过一遍 ``RateLimiter``（跨进程，1 次/秒）。

3. **限流识别 + 重试**：东方财富 ``push2`` 系列接口在短时间高频访问后会直接断开连接
   （实测会抛 ``Push2RateLimitError``，首次约 5 分钟恢复，反复触发可能 40 分钟以上）。
   命中后不重试、立即上抛，由调度器整体冷却，避免越试越久。
"""

from __future__ import annotations

import logging
import time
from typing import Callable

import pandas as pd

from data.akshare.ratelimit import RateLimiter

logger = logging.getLogger("data.akshare.sources")

# 新浪指数日线 / 个股日线返回的列名
_STD_MAP = {
    "date": "trade_date", "日期": "trade_date", "trade_date": "trade_date",
    "open": "open", "开盘": "open", "开盘价": "open",
    "high": "high", "最高": "high", "最高价": "high",
    "low": "low", "最低": "low", "最低价": "low",
    "close": "close", "收盘": "close", "收盘价": "close",
    "volume": "volume", "成交量": "volume",
    "amount": "amount", "成交额": "amount",
}


class DataSourceBlocked(RuntimeError):
    """被数据源限流/封禁，需要冷却后重试。"""


class DataSourceEmpty(RuntimeError):
    """接口正常返回，但该标的没有数据（退市、代码不存在等）。"""


def _find_callable(*names: str) -> Callable | None:
    import akshare as ak

    for name in names:
        fn = getattr(ak, name, None)
        if callable(fn):
            return fn
    return None


def _is_blocked(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}"
    return any(
        key in text
        for key in ("Push2RateLimitError", "限流", "RemoteDisconnected", "ProxyError", "ConnectionError")
    )


class AkshareSource:
    """AKShare 的受控调用入口。"""

    def __init__(self, limiter: RateLimiter, max_retries: int = 3,
                 retry_backoff: float = 5.0) -> None:
        self.limiter = limiter
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.requests = 0

    # ------------------------------------------------------------------ #
    def _call(self, label: str, fn: Callable, *args, **kwargs) -> pd.DataFrame:
        last_exc: BaseException | None = None
        for attempt in range(1, self.max_retries + 1):
            self.limiter.wait()
            self.requests += 1
            try:
                result = fn(*args, **kwargs)
                if result is None:
                    raise DataSourceEmpty(f"{label} 返回空")
                return result
            except DataSourceEmpty:
                raise
            except Exception as exc:  # noqa: BLE001
                if _is_blocked(exc):
                    # 限流时继续重试只会延长封禁，直接上抛交给上层冷却
                    raise DataSourceBlocked(str(exc)) from exc
                last_exc = exc
                wait = self.retry_backoff * (2 ** (attempt - 1))
                logger.warning("%s 第 %d 次失败（%s），%.1fs 后重试", label, attempt, exc, wait)
                if attempt < self.max_retries:
                    time.sleep(wait)
        raise RuntimeError(f"{label} 重试 {self.max_retries} 次仍失败: {last_exc}") from last_exc

    # ------------------------------------------------------------------ #
    # 交易日历
    # ------------------------------------------------------------------ #
    def calendar(self) -> pd.DataFrame:
        fn = _find_callable("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina")
        if fn is None:
            raise RuntimeError("找不到交易日历接口，请检查 akshare 版本")
        raw = self._call("交易日历", fn)
        col = "trade_date" if "trade_date" in raw.columns else raw.columns[0]
        out = pd.DataFrame({"trade_date": pd.to_datetime(raw[col]).dt.strftime("%Y-%m-%d")})
        return out.drop_duplicates().sort_values("trade_date").reset_index(drop=True)

    # ------------------------------------------------------------------ #
    # 行情
    # ------------------------------------------------------------------ #
    def index_daily(self, symbol: str) -> pd.DataFrame:
        """指数日线。symbol 形如 ``sh000001``。"""
        fn = _find_callable("index_zh_daily_sina", "stock_zh_index_daily", "index_zh_daily_tx")
        if fn is None:
            raise RuntimeError("找不到指数日线接口")
        raw = self._call(f"指数日线 {symbol}", fn, symbol=symbol)
        return self._normalize(raw, symbol, sec_type="index")

    def stock_daily(self, symbol: str) -> pd.DataFrame:
        """个股日线（不复权）。symbol 形如 ``sh600000``。"""
        fn = _find_callable("stock_zh_a_hist_sina", "stock_zh_a_daily")
        if fn is None:
            raise RuntimeError("找不到个股日线接口")
        raw = self._call(f"个股日线 {symbol}", fn, symbol=symbol)
        return self._normalize(raw, symbol, sec_type="stock")

    def daily(self, symbol: str, sec_type: str) -> pd.DataFrame:
        return self.index_daily(symbol) if sec_type == "index" else self.stock_daily(symbol)

    @staticmethod
    def _normalize(raw: pd.DataFrame, symbol: str, sec_type: str) -> pd.DataFrame:
        if raw is None or raw.empty:
            raise DataSourceEmpty(f"{symbol} 无数据")

        df = raw.rename(columns={c: _STD_MAP.get(str(c).strip(), str(c).strip()) for c in raw.columns})
        if "trade_date" not in df.columns:
            raise DataSourceEmpty(f"{symbol} 返回结果缺少日期列: {list(raw.columns)}")

        df = df.copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")

        for col in ("open", "high", "low", "close", "volume", "amount"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            else:
                df[col] = pd.NA

        keep = ["trade_date", "open", "high", "low", "close", "volume", "amount"]
        df = df[keep]
        # 收盘价缺失的行没有价值，直接丢弃
        df = df.dropna(subset=["close"])
        df = df[df["close"] > 0]
        # 同一日期只保留最后一条
        df = df.drop_duplicates(subset=["trade_date"], keep="last")
        df = df.sort_values("trade_date").reset_index(drop=True)

        if df.empty:
            raise DataSourceEmpty(f"{symbol} 清洗后无有效记录")
        return df

    # ------------------------------------------------------------------ #
    # 证券清单
    # ------------------------------------------------------------------ #
    def index_catalog(self) -> pd.DataFrame:
        """指数清单：code / name / publish_date。"""
        fn = _find_callable("index_stock_info", "index_stock_info_sina")
        if fn is None:
            raise RuntimeError("找不到指数清单接口")
        raw = self._call("指数清单", fn)
        df = pd.DataFrame({
            "code": raw["index_code"].astype(str).str.zfill(6),
            "name": raw["display_name"].astype(str).str.strip(),
            "publish_date": pd.to_datetime(
                raw.get("publish_date"), errors="coerce"
            ).dt.strftime("%Y-%m-%d"),
        })
        return df.drop_duplicates(subset=["code"]).reset_index(drop=True)

    def stock_catalog(self, include_delisted: bool = True) -> pd.DataFrame:
        """A 股清单（含退市）。返回 code/name/market/list_date/is_delisted/delist_date。"""
        frames: list[pd.DataFrame] = []

        sh = _find_callable("stock_info_sh_name_code")
        if sh:
            raw = self._call("沪市代码表", sh)
            frames.append(pd.DataFrame({
                "code": raw["证券代码"].astype(str).str.zfill(6),
                "name": raw["证券简称"].astype(str).str.strip(),
                "market": "sh",
                "list_date": pd.to_datetime(
                    raw.get("上市日期"), errors="coerce"
                ).dt.strftime("%Y-%m-%d"),
                "is_delisted": 0,
                "delist_date": None,
            }))

        sz = _find_callable("stock_info_sz_name_code")
        if sz:
            raw = self._call("深市代码表", sz)
            frames.append(pd.DataFrame({
                "code": raw["A股代码"].astype(str).str.zfill(6),
                "name": raw["A股简称"].astype(str).str.strip(),
                "market": "sz",
                "list_date": pd.to_datetime(
                    raw.get("A股上市日期"), errors="coerce"
                ).dt.strftime("%Y-%m-%d"),
                "is_delisted": 0,
                "delist_date": None,
            }))

        bj = _find_callable("stock_info_bj_name_code")
        if bj:
            try:
                raw = self._call("北交所代码表", bj)
                frames.append(pd.DataFrame({
                    "code": raw["证券代码"].astype(str).str.zfill(6),
                    "name": raw["证券简称"].astype(str).str.strip(),
                    "market": "bj",
                    "list_date": pd.to_datetime(
                        raw.get("上市日期"), errors="coerce"
                    ).dt.strftime("%Y-%m-%d"),
                    "is_delisted": 0,
                    "delist_date": None,
                }))
            except Exception as exc:  # noqa: BLE001
                logger.warning("北交所代码表获取失败，跳过: %s", exc)

        if include_delisted:
            for market, names, code_col, name_col, list_col, delist_col in (
                ("sh", ("stock_info_sh_delist",), "公司代码", "公司简称", "上市日期", "暂停上市日期"),
                ("sz", ("stock_info_sz_delist",), "证券代码", "证券简称", "上市日期", "终止上市日期"),
            ):
                fn = _find_callable(*names)
                if fn is None:
                    continue
                try:
                    raw = self._call(f"{market}退市清单", fn)
                    frames.append(pd.DataFrame({
                        "code": raw[code_col].astype(str).str.zfill(6),
                        "name": raw[name_col].astype(str).str.strip(),
                        "market": market,
                        "list_date": pd.to_datetime(
                            raw.get(list_col), errors="coerce"
                        ).dt.strftime("%Y-%m-%d"),
                        "is_delisted": 1,
                        "delist_date": pd.to_datetime(
                            raw.get(delist_col), errors="coerce"
                        ).dt.strftime("%Y-%m-%d"),
                    }))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("%s 退市清单获取失败，跳过: %s", market, exc)

        if not frames:
            raise RuntimeError("未能获取任何证券代码表")

        out = pd.concat(frames, ignore_index=True)
        # 同一代码可能既在在市表又在退市表，退市信息优先
        out = out.sort_values(["code", "market", "is_delisted"])
        out = out.drop_duplicates(subset=["code", "market"], keep="last")
        return out.reset_index(drop=True)
