"""倒序同步核心。

同步模型
--------
每只证券维护一个「游标」（``cursor_date``），含义是 **下一个待同步的交易日**。

* 首次同步：游标 = 当前最新可用交易日，``remaining_days`` = 该日到上市日的交易日数。
* 每次任务：从游标开始**按日期倒序**取出 ``chunk_days`` 个交易日写库，
  即 20261126 → 20261125 → 20261124 ……；写完把游标前移一个交易日，
  并重算 ``remaining_days``（剩余未同步交易日数）。
* 游标走到上市日之前 → ``is_completed=1``、``remaining_days=0``、``status='done'``。
* 隔天新增的交易日会让 ``daily_end < 最新交易日``，此时自动「重开」这只证券，
  把新交易日按倒序补进来。

两个容易踩空的地方，这里显式处理了：

1. **「剩余天数」必须是交易日，不是自然日**。否则含周末节假日，数字会虚高约 30%，
   而且和「上市那天」对不上。
2. **游标 ≠ 数据行数**。停牌股在日历里有交易日但没有 K 线，如果拿行数判断进度，
   这类票永远同步不完。所以进度只由游标决定，行数另存 ``loaded_bars`` 供核对。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from data.factors import refresh_symbol

import pandas as pd

from data.core.config import SyncConfig
from data.akshare.sources import AkshareSource, DataSourceBlocked, DataSourceEmpty
from data.store import (
    STATUS_DONE,
    STATUS_ERROR,
    STATUS_NO_DATA,
    STATUS_PENDING,
    STATUS_SYNCING,
    Store,
    now_iso,
)

logger = logging.getLogger("data.akshare.syncer")


@dataclass
class RunReport:
    run_id: int | None = None
    trigger: str = "manual"
    symbols: int = 0          # 已处理只数
    total: int = 0            # 本轮计划只数（用于页面进度）
    bars_written: int = 0
    requests: int = 0
    skipped: int = 0
    failed: int = 0
    status: str = "ok"
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"标的 {self.symbols}"
            + (f"/{self.total}" if self.total and self.total != self.symbols else ""),
            f"写入 {self.bars_written} 行",
            f"请求 {self.requests} 次",
            f"跳过 {self.skipped}",
            f"失败 {self.failed}",
            f"状态 {self.status}",
        ]
        return " | ".join(parts)


# 每处理完一只证券回调一次：done, total, 当前报告（供上层落进度）
ProgressHook = Callable[[int, int, RunReport], None]
# 每只证券开始前询问一次：True 表示请求停止
StopHook = Callable[[], bool]


class Syncer:
    def __init__(self, store: Store, source: AkshareSource, config: SyncConfig) -> None:
        self.store = store
        self.source = source
        self.config = config
        self._calendar: list[str] | None = None
        # 写完一只票顺手补复权因子（本地判断，通常不联网）。
        # 排障或只想尽快灌行情时可设 FIN_FACTOR_REFRESH=0 关掉。
        self.factor_refresh = os.environ.get("FIN_FACTOR_REFRESH", "1") != "0"
        # 每轮跑完自动做一次数据体检（约 20-30 秒，只读）。
        # 关掉的方式：FIN_HEALTH_CHECK=0，或测试里直接把实例属性设 False。
        self.health_check = os.environ.get("FIN_HEALTH_CHECK", "1") != "0"

    # ------------------------------------------------------------------ #
    # 时间与日历
    # ------------------------------------------------------------------ #
    def cutoff_date(self, now: datetime | None = None) -> str:
        """当前「可用」的最新日期。

        收盘后（默认 15:30）才把当天算作已完整；盘中运行则只到昨天，
        否则会把半根 K 线当收盘价落库，而且游标一推进就再也不会自我纠正。
        """
        tz = ZoneInfo(self.config.timezone)
        moment = (now or datetime.now(tz)).astimezone(tz)
        close_at = moment.replace(
            hour=self.config.close_hour, minute=self.config.close_minute,
            second=0, microsecond=0,
        )
        target = moment.date() if moment >= close_at else moment.date() - timedelta(days=1)
        return target.strftime("%Y-%m-%d")

    def ensure_calendar(self) -> int:
        """同步交易日历（每次任务都刷一次，只多一天，成本极低）。"""
        df = self.source.calendar()
        count = self.store.save_calendar(df["trade_date"].tolist())
        self._calendar = None
        logger.info("交易日历已更新：%d 条，范围 %s ~ %s", count, df["trade_date"].iloc[0],
                    df["trade_date"].iloc[-1])
        return count

    @property
    def calendar(self) -> list[str]:
        if self._calendar is None:
            self._calendar = self.store.trading_days()
        return self._calendar

    def _latest_trading_day(self, cutoff: str) -> str | None:
        days = [d for d in self.calendar if d <= cutoff]
        return days[-1] if days else None

    def _trading_days_between(self, start: str, end: str) -> list[str]:
        return [d for d in self.calendar if start <= d <= end]

    # ------------------------------------------------------------------ #
    # 证券清单
    # ------------------------------------------------------------------ #
    def seed_universe(self, symbols: list[str] | None = None,
                      include_stocks: bool | None = None) -> int:
        """把标的写入同步表（幂等）。symbols 为空时取配置里的种子标的。"""
        targets = symbols or self.config.seed_indices
        include_stocks = self.config.seed_stocks if include_stocks is None else include_stocks
        kinds = {s: infer_sec_type(s) for s in targets}

        # 名称/上市日从清单补，缺失不阻塞同步
        index_names: dict[str, str] = {}
        if "index" in kinds.values():
            try:
                catalog = self.source.index_catalog()
                index_names = dict(zip(catalog["code"], catalog["name"]))
            except Exception as exc:  # noqa: BLE001
                logger.warning("指数清单获取失败，名称留空: %s", exc)

        stock_meta: dict[str, dict[str, object]] = {}
        if "stock" in kinds.values() or include_stocks:
            try:
                catalog = self.source.stock_catalog(include_delisted=True)
                for row in catalog.itertuples(index=False):
                    stock_meta[f"{row.market}{row.code}"] = {
                        "name": row.name,
                        "list_date": row.list_date,
                        "is_delisted": int(row.is_delisted or 0),
                        "delist_date": row.delist_date,
                    }
                logger.info("证券清单：%d 只（含退市）", len(stock_meta))
            except Exception as exc:  # noqa: BLE001
                logger.error("证券清单获取失败: %s", exc)

        records: list[dict[str, object]] = []
        for symbol in targets:
            market, code = symbol[:2], symbol[2:]
            sec_type = kinds[symbol]
            record: dict[str, object] = {
                "symbol": symbol,
                "code": code,
                "market": market,
                "sec_type": sec_type,
            }
            if sec_type == "index":
                record["name"] = index_names.get(code)
            else:
                record.update(stock_meta.get(symbol, {}))
            records.append(record)

        if include_stocks:
            for symbol, meta in stock_meta.items():
                records.append({
                    "symbol": symbol,
                    "code": symbol[2:],
                    "market": symbol[:2],
                    "sec_type": "stock",
                    **meta,
                })

        count = self.store.upsert_symbols(records)
        logger.info("证券清单写入完成：%d 条", count)
        return count

    # ------------------------------------------------------------------ #
    # 单只证券
    # ------------------------------------------------------------------ #
    def sync_symbol(self, symbol: str, chunk_days: int | None = None,
                    cutoff: str | None = None, touch: bool = True) -> dict[str, object]:
        """同步一只证券，返回本次结果摘要。

        ``touch=False``：已追平时不单独写 ``last_sync_at``，交给 ``run()`` 批量提交。
        """
        chunk = self.config.chunk_days if chunk_days is None else chunk_days
        cutoff = cutoff or self.cutoff_date()
        latest = self._latest_trading_day(cutoff)
        if latest is None:
            raise RuntimeError(f"交易日历为空或未覆盖 {cutoff}")

        row = self.store.get_symbol(symbol)
        if row is None:
            raise KeyError(f"同步表中没有 {symbol}，请先执行 universe")

        if row["status"] == STATUS_NO_DATA:
            return {"symbol": symbol, "status": "skip", "reason": "源无数据"}

        # 退市股的行情不会再增长，补完之后不必再请求，省一次配额
        if row["is_delisted"] and row["is_completed"] and row["daily_end"]:
            return {"symbol": symbol, "status": "done", "written": 0, "reason": "已退市"}

        # 库里已经是最新交易日：直接返回，**不要再去拉全历史**。
        #
        # 新浪的 `stock_zh_a_hist_sina` 只接受 symbol，一次返回该标的全部历史，
        # 单只约 2 秒。原先这条判断写在下拉取之后，等于「为了确认没有新数据，
        # 把 5332 只的全历史重新下了一遍」——一轮 3 小时，其中 99.9% 是白传。
        # 挪到请求之前后，无新增交易日的日子全量检查只要几秒（纯本地比对）。
        if row["is_completed"] and row["daily_end"] and latest <= row["daily_end"]:
            # 顺手把「今天检查过」记上。批量跑时 touch=False，由 run() 收集后一次
            # 提交：5332 只逐只写要 3 分钟，批量写不到 1 秒。
            if touch or row["status"] != STATUS_DONE or int(row["remaining_days"] or 0) != 0:
                self.store.update_symbol(
                    symbol, status=STATUS_DONE, is_completed=1, remaining_days=0,
                    last_sync_at=now_iso(),
                )
            return {"symbol": symbol, "status": "done", "written": 0, "up_to_date": True}

        # ---- 1. 拉取（一次请求拿到该标的完整历史）----
        try:
            raw = self.source.daily(symbol, row["sec_type"])
        except DataSourceEmpty as exc:
            self.store.update_symbol(
                symbol, status=STATUS_NO_DATA, is_completed=0,
                remaining_days=0, last_error=str(exc), last_sync_at=now_iso(),
            )
            return {"symbol": symbol, "status": "no_data", "reason": str(exc)}

        # 只保留「可用日期」之前的数据，避免盘中半根 K 线入库
        df = raw[raw["trade_date"] <= latest]
        if df.empty:
            self.store.update_symbol(
                symbol, status=STATUS_NO_DATA, is_completed=0, remaining_days=0,
                last_error=f"{latest} 之前无数据", last_sync_at=now_iso(),
            )
            return {"symbol": symbol, "status": "no_data", "reason": "区间内无数据"}

        actual_start = str(df["trade_date"].iloc[0])
        actual_end = str(df["trade_date"].iloc[-1])

        # 上市日：交易所披露值与实际首日取更早者，避免指数基日（1990-12-19）
        # 早于披露日（1991-07-15）时漏掉最早一段数据
        list_date = row["list_date"]
        if not list_date or actual_start < list_date:
            list_date = actual_start

        # ---- 2. 判断本次该补哪一段 ----
        # 两种情形必须分开处理，否则「已完成后重跑」会把整段历史重写一遍：
        #   a) 回补中（is_completed=0）：从游标往上市日方向倒着走，chunk 限制本次深度
        #   b) 已补完（is_completed=1）：只处理 daily_end 之后新增的交易日，一次写完
        daily_end = row["daily_end"]
        completed_before = bool(row["is_completed"])

        if completed_before:
            # 「已到最新交易日」在函数开头就返回了，走到这里的 completed 票只有
            # 「库里落后了几天」的增量情形
            lower_bound = daily_end or list_date
            pending = [d for d in self._trading_days_between(lower_bound, latest) if d > lower_bound]
        else:
            upper = row["cursor_date"] or latest
            pending = self._trading_days_between(list_date, upper)

        pending.reverse()  # 倒序：最新在前
        if not pending:
            self.store.update_symbol(
                symbol, status=STATUS_DONE, is_completed=1, remaining_days=0,
                cursor_date=None, list_date=list_date, last_sync_at=now_iso(),
            )
            return {"symbol": symbol, "status": "done", "written": 0}

        if completed_before:
            take = pending          # 增量段全写
        else:
            take = pending if chunk <= 0 else pending[:chunk]
        take_set = set(take)

        # ---- 4. 严格按日期倒序写库（单事务批量提交，避免逐行 commit）----
        rows: list[tuple] = []
        volume_unit = row["volume_unit"] or "股"
        # 先按日期建索引，避免在循环里反复做全表布尔筛选
        by_date = {d: g.iloc[-1] for d, g in df.groupby("trade_date", sort=False)}
        # take 已按日期倒序排列：20261126 → 20261125 → ……
        for trade_date in take:
            r = by_date.get(trade_date)
            if r is None:
                continue  # 当日停牌/无成交，属于正常缺行
            rows.append((
                symbol, trade_date,
                _f(r["open"]), _f(r["high"]), _f(r["low"]), _f(r["close"]),
                _i(r["volume"]), _f(r["amount"]),
                None, None, volume_unit, "akshare", now_iso(),
            ))
        written = self.store.upsert_bars(rows)

        # ---- 4.5 补齐复权因子 ----
        # 新写入的日线 adj_factor 是空的。绝大多数情况下本地 gbbq 没有新事件，
        # 这一步只是把已有因子套到新行上（不联网）；真的刚除权过才重取一次。
        if written and self.factor_refresh:
            try:
                refresh_symbol(self.store, symbol)
            except Exception as exc:  # noqa: BLE001 - 因子不该挡住行情落库
                logger.warning("%s 复权因子刷新失败（不影响行情）: %s", symbol, exc)

        # ---- 5. 推进游标 ----
        oldest = min(take_set)
        cal = self.calendar
        idx = cal.index(oldest)

        if completed_before:
            # 增量段一次性写完，仍是「已完成」，游标不需要退回历史
            new_cursor, remaining, completed, status = None, 0, 1, STATUS_DONE
        else:
            prev_day = cal[idx - 1] if idx > 0 else None
            earlier = [d for d in cal if d < oldest and d >= list_date]
            remaining = len(earlier)
            if prev_day is None or prev_day < list_date:
                new_cursor, remaining, completed = None, 0, 1
                status = STATUS_DONE
            else:
                new_cursor, completed = prev_day, 0
                status = STATUS_SYNCING if remaining else STATUS_DONE

        start_in_db, end_in_db, bars = self.store.bar_range(symbol)
        self.store.update_symbol(
            symbol,
            list_date=list_date,
            cursor_date=new_cursor,
            remaining_days=remaining,
            is_completed=completed,
            status=status,
            daily_start=start_in_db,
            daily_end=end_in_db,
            loaded_bars=bars,
            retry_count=0,
            last_error=None,
            last_sync_at=now_iso(),
        )

        return {
            "symbol": symbol,
            "status": status,
            "written": written,
            "window": f"{oldest}~{max(take_set)}",
            "remaining": remaining,
            "completed": completed,
        }

    # ------------------------------------------------------------------ #
    # 批量任务
    # ------------------------------------------------------------------ #
    def run(self, symbols: list[str] | None = None, chunk_days: int | None = None,
            trigger: str = "manual", refresh_calendar: bool = True,
            on_progress: "ProgressHook | None" = None,
            should_stop: "StopHook | None" = None) -> RunReport:
        """跑一轮同步。

        ``on_progress(done, total, report)``：每处理完一只回调一次，供调用方落进度
        （Web 控制台「已完成 12/500」）。写盘频率由调用方自己节流。

        ``should_stop()``：每只票开始前询问一次。返回 True 则以 ``interrupted``
        结束——这是「优雅停止」的落点：不会把正在写的分片打断在半路。
        """
        report = RunReport(trigger=trigger)
        report.run_id = self.store.start_run(trigger)

        try:
            if refresh_calendar:
                self.ensure_calendar()

            if symbols:
                targets = symbols
            else:
                # 回补阶段（还有未完成的票）：每轮限量推进，一轮跑太久会很脆
                targets = [
                    r["symbol"]
                    for r in self.store.list_symbols(
                        only_pending=True, limit=self.config.max_symbols_per_run
                    )
                ]
                if targets:
                    report.notes.append(f"回补 {len(targets)} 只")
                else:
                    # 增量阶段（全部补完，只等新交易日）：必须全量。
                    #
                    # ``list_symbols`` 的排序是 ``is_completed, remaining_days DESC, id``，
                    # 全部完成之后前两项对所有票都相同，就退化成按 id 升序。此时若仍用
                    # ``max_symbols_per_run`` 截断，每轮取到的都是同一批 id 最小的票，
                    # 排在后面的永远轮不到——它们的 daily_end 会停在旧日期，且不会自愈。
                    #
                    # 全量的额外成本：已追平的票在 ``sync_symbol`` 的第一道判断
                    # （``latest <= daily_end``）就返回，0 次请求，只花一次本地日历比对。
                    # 所以中断后重跑也是安全的，跑过的票很便宜。
                    targets = [r["symbol"] for r in self.store.list_symbols()]
                    report.notes.append(f"增量检查 {len(targets)} 只（全量）")

            report.total = len(targets)

            if not targets:
                report.status = "empty"
                report.notes.append("同步表为空，请先执行 universe")
                return report

            cutoff = self.cutoff_date()
            report.notes.append(f"数据截断日 {cutoff}")
            touched: list[str] = []

            for symbol in targets:
                if should_stop is not None and should_stop():
                    report.status = "interrupted"
                    report.notes.append(f"收到停止请求，已完成 {report.symbols}/{report.total} 只")
                    logger.warning("收到停止请求，在 %s 之前中断", symbol)
                    break

                report.symbols += 1
                try:
                    result = self.sync_symbol(
                        symbol, chunk_days=chunk_days, cutoff=cutoff, touch=False
                    )
                    if result.get("up_to_date"):
                        touched.append(symbol)
                    if result.get("status") == "skip":
                        report.skipped += 1
                    elif result.get("status") == "no_data":
                        report.skipped += 1
                    else:
                        report.bars_written += int(result.get("written") or 0)
                    logger.info("%s -> %s", symbol, result)
                except DataSourceBlocked as exc:
                    report.status = "blocked"
                    report.notes.append(f"数据源限流，本次中止：{exc}")
                    self._mark_error(symbol, f"限流: {exc}")
                    logger.error("数据源限流，任务中止: %s", exc)
                    break
                except Exception as exc:  # noqa: BLE001
                    report.failed += 1
                    self._mark_error(symbol, str(exc))
                    logger.exception("%s 同步失败", symbol)

                if on_progress is not None:
                    try:
                        on_progress(report.symbols, report.total, report)
                    except Exception:  # noqa: BLE001 - 进度写失败不能拖垮同步
                        logger.debug("进度回调失败", exc_info=True)

            if touched:
                self.store.touch_symbols(touched)
                logger.info("已追平 %d 只，批量刷新 last_sync_at", len(touched))

            report.requests = self.source.requests
            if self.health_check:
                self._run_health(report)
            return report
        finally:
            self.store.finish_run(
                report.run_id,
                symbols=report.symbols,
                bars_written=report.bars_written,
                requests=report.requests,
                status=report.status,
                detail="; ".join(report.notes)[:2000],
            )

    def _run_health(self, report: RunReport) -> None:
        """一轮跑完做一次体检，把结论写进本轮 note 与日志。

        体检失败（自身抛异常）不能影响同步结论——数据已经写进去了，
        把它降级成一条 note 就够了。
        """
        from data import health

        try:
            result = health.run_health(
                self.store, self.config, current_run=report.run_id
            )
            health.save_report(result, self.config.state_dir / "health.json")
        except Exception as exc:  # noqa: BLE001
            report.notes.append(f"体检未完成：{type(exc).__name__}: {exc}")
            logger.warning("数据体检失败", exc_info=True)
            return

        report.notes.append(f"体检 {result.grade.upper()}（{result.summary()}）")
        for check in result.failed():
            logger.warning("体检 %s %s：%s", check.grade.upper(), check.title, check.value)
            report.notes.append(f"{check.grade} {check.key}: {check.value}")

    def _mark_error(self, symbol: str, message: str) -> None:
        row = self.store.get_symbol(symbol)
        retry = int((row or {}).get("retry_count") or 0) + 1
        self.store.update_symbol(
            symbol, status=STATUS_ERROR, retry_count=retry,
            last_error=message[:500], last_sync_at=now_iso(),
        )

    # ------------------------------------------------------------------ #
    # 校验
    # ------------------------------------------------------------------ #
    def verify(self, symbol: str, sample: int = 5000) -> dict[str, object]:
        """按数据字典第六节做落库校验。"""
        frame = self.store.bars(symbol)
        if frame.empty:
            return {"symbol": symbol, "rows": 0, "ok": False, "issues": ["无数据"]}

        issues: list[str] = []
        check = frame.tail(sample)

        bad_hl = int(((check["close"] > check["high"]) | (check["close"] < check["low"])
                      | (check["high"] < check["low"])).sum())
        if bad_hl:
            issues.append(f"{bad_hl} 行 close 不在 [low, high] 内")

        dup = int(check.duplicated(subset=["trade_date"]).sum())
        if dup:
            issues.append(f"{dup} 个重复交易日")

        non_pos = int((check["volume"].fillna(0) <= 0).sum())
        if non_pos:
            issues.append(f"{non_pos} 行成交量 <= 0")

        amount = check["amount"]
        price_from_amount = None
        if amount.notna().any() and (amount > 0).any():
            ratio = (amount / check["volume"].replace(0, pd.NA)).dropna()
            ratio = ratio[ratio > 0]
            if not ratio.empty:
                price_from_amount = float(ratio.median())
                med = price_from_amount
                if not (0.05 <= med <= 20000):
                    issues.append(f"amount/volume 中位数 {med:.2f} 不在合理区间，成交量单位可能不对")

        cal = set(self.calendar)
        off_calendar = [d for d in check["trade_date"] if cal and d not in cal]
        if off_calendar:
            issues.append(f"{len(off_calendar)} 个日期不在交易日历中（如 {off_calendar[0]}）")

        return {
            "symbol": symbol,
            "rows": int(len(frame)),
            "range": f"{frame['trade_date'].iloc[0]} ~ {frame['trade_date'].iloc[-1]}",
            "implied_price": round(price_from_amount, 4) if price_from_amount else None,
            "ok": not issues,
            "issues": issues,
        }

    # ------------------------------------------------------------------ #
    # 导出
    # ------------------------------------------------------------------ #
    def export_csv(self, symbol: str) -> str | None:
        frame = self.store.bars(symbol)
        if frame.empty:
            return None
        market, code = symbol[:2], symbol[2:]
        target = self.config.daily_dir / market / f"{code}.csv"
        target.parent.mkdir(parents=True, exist_ok=True)
        frame.to_csv(target, index=False, encoding="utf-8-sig")
        return str(target)


INDEX_CODE_PREFIXES = {"sh": ("000",), "sz": ("399",)}


def infer_sec_type(symbol: str) -> str:
    """按代码前缀推断是指数还是个股。

    沪市指数为 000xxx（000001 上证指数），深市指数为 399xxx（399001 深证成指）；
    其余一律按个股处理。注意 ``000001`` 在两个市场含义不同：
    ``sh000001`` 是上证指数，``sz000001`` 是平安银行——这也是同步表必须用
    ``市场+代码`` 而不是 6 位代码做主键的原因。
    """
    market, code = symbol[:2], symbol[2:]
    return "index" if any(code.startswith(p) for p in INDEX_CODE_PREFIXES.get(market, ())) else "stock"


def _f(value: object) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _i(value: object) -> int | None:
    try:
        if value is None or pd.isna(value):
            return None
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None
