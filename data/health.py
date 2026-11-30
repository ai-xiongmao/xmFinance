"""数据体检：每轮同步跑完自动做一遍，也可以手动执行。

为什么需要它
------------
同步只保证「请求成功、行数写进去了」，不保证「写进去的东西是对的」。
历史上踩过的几类坑都属于后者：成交量单位混了（手 / 股）、停牌日被塞进一根
0 成交量的 K 线、复权因子漏了股改导致 2006 年前收益率算错、日期落在非交易日。

所以这里的每一项都给两样东西：**实际值**和**判据**。只说「有 N 行异常」没有意义，
得说清「标准是什么、差多少、从哪天开始」。

四组
----
* 完整性：该有的行有没有——行数与元数据对账、标的覆盖、因子覆盖
* 准确性：值本身对不对——OHLC 关系、成交量单位、复权后有没有凭空跳空
* 一致性：跨表对不对——日期是否在交易日历、后复权价是否等于收盘价乘因子
* 新鲜度：数据与进程是不是活着——最新交易日、心跳、上一轮运行记录

判级
----
``ok``   达标
``warn`` 有偏差但属于历史遗留或可解释（例如 1994 年的老数据本身有瑕疵）
``fail`` 新数据出问题了，或者结构性缺口（必须处置）

合计判级取最差的一项。CLI 在 fail 时返回 1，``--strict`` 时 warn 也返回 1。
"""

from __future__ import annotations

import json
import os
import sys
import time
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

OK, WARN, FAIL = "ok", "warn", "fail"
_RANK = {OK: 0, WARN: 1, FAIL: 2}

# 1990 年代的数据来自不同渠道，OHLC 关系、成交额缺失都有历史瑕疵。
# 判据一律分两段：这个日期之后不允许出现，之前允许但要说清有多少。
MODERN_FROM = "2000-01-01"

# 复权后单日涨跌超过这个幅度就要解释：新股首日、退市整理期、重组复牌都不设涨跌停。
JUMP_LIMIT = 0.31
# 原始收益与复权收益差在这个范围内，视为同一件事（都是真实行情）
JUMP_TOLERANCE = 0.05

# 非退市标的里，最新交易日有行情的比例下限。留 3% 给停牌股。
FRESH_COVERAGE = 0.97

# 心跳超过这么久就不算活着了
HEARTBEAT_STALE = 180
# 一轮跑这么久还没收尾，基本可以认定卡死
RUN_STALE = 7200


@dataclass
class Check:
    """一项体检结果。``standard`` 是判据，写给人看，不是给程序看的。"""

    key: str
    group: str
    title: str
    standard: str
    grade: str = OK
    value: str = ""
    detail: list[str] = field(default_factory=list)
    ms: int = 0

    def line(self) -> str:
        icon = {OK: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]"}[self.grade]
        return f"{icon} {self.title}：{self.value}"


@dataclass
class HealthReport:
    generated_at: str = ""
    expected_day: str = ""
    checks: list[Check] = field(default_factory=list)
    elapsed_ms: int = 0

    @property
    def grade(self) -> str:
        return max((c.grade for c in self.checks), key=lambda g: _RANK[g], default=OK)

    def counts(self) -> dict[str, int]:
        out = {OK: 0, WARN: 0, FAIL: 0}
        for c in self.checks:
            out[c.grade] += 1
        return out

    def summary(self) -> str:
        n = self.counts()
        return f"{self.grade.upper()} · 达标 {n[OK]} / 提示 {n[WARN]} / 异常 {n[FAIL]}"

    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.grade != OK]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "expected_day": self.expected_day,
            "grade": self.grade,
            "elapsed_ms": self.elapsed_ms,
            "checks": [asdict(c) for c in self.checks],
        }


# ---------------------------------------------------------------------- #
# 小工具
# ---------------------------------------------------------------------- #
def _pid_alive(pid: int) -> bool:
    """判断 pid 是否真活着。

    Windows 上 ``os.kill(pid, 0)`` 不是「探测」而是真发信号量，所以走
    ``OpenProcess + GetExitCodeProcess``。``STILL_ACTIVE`` 是 259。
    """
    if not pid:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _fmt(n: int | float) -> str:
    if isinstance(n, float):
        return f"{n:,.2f}"
    return f"{n:,}"


def _expected_day(conn: Any, config: Any) -> str:
    """最近一个「已经收盘」的交易日。

    收盘前跑体检时，当天不算数——否则 15:00 之前会一直报「数据不新鲜」。
    """
    tz = ZoneInfo(getattr(config, "timezone", "Asia/Shanghai") or "Asia/Shanghai")
    now = datetime.now(tz)
    limit = now.date()
    close_at = (int(getattr(config, "close_hour", 15)), int(getattr(config, "close_minute", 30)))
    if (now.hour, now.minute) < close_at:
        limit -= timedelta(days=1)
    row = conn.execute(
        "SELECT MAX(trade_date) FROM trade_calendar WHERE is_open=1 AND trade_date <= ?",
        (limit.isoformat(),),
    ).fetchone()
    return (row[0] if row and row[0] else "")


# ---------------------------------------------------------------------- #
# 完整性
# ---------------------------------------------------------------------- #
def _check_rows_meta(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """行数与 stock_sync 里的 loaded_bars / daily_start / daily_end 对账。"""
    rows = conn.execute(
        """
        SELECT x.symbol, x.n, s.loaded_bars, x.mn, s.daily_start, x.mx, s.daily_end
        FROM (SELECT symbol, COUNT(*) n, MIN(trade_date) mn, MAX(trade_date) mx
              FROM daily_bar GROUP BY symbol) x
        JOIN stock_sync s ON s.symbol = x.symbol
        WHERE x.n <> s.loaded_bars
           OR IFNULL(x.mn,'') <> IFNULL(s.daily_start,'')
           OR IFNULL(x.mx,'') <> IFNULL(s.daily_end,'')
        """
    ).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM stock_sync").fetchone()[0]
    if not rows:
        return OK, f"{_fmt(total)} 只全部一致", []
    detail = [
        f"{r[0]} 实际 {r[1]} 行 / 记录 {r[2]} 行，区间 {r[3]}~{r[5]} vs {r[4]}~{r[6]}"
        for r in rows[:8]
    ]
    grade = WARN if len(rows) <= 5 else FAIL
    return grade, f"{len(rows)} / {_fmt(total)} 只不一致", detail


def _check_symbol_coverage(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """同步表与日线表必须互为子集，不能有「有记录没数据」或「有数据没记录」。"""
    no_bars = conn.execute(
        "SELECT COUNT(*) FROM stock_sync s "
        "WHERE NOT EXISTS (SELECT 1 FROM daily_bar d WHERE d.symbol = s.symbol)"
    ).fetchone()[0]
    no_meta = conn.execute(
        "SELECT COUNT(*) FROM (SELECT DISTINCT symbol FROM daily_bar) d "
        "WHERE NOT EXISTS (SELECT 1 FROM stock_sync s WHERE s.symbol = d.symbol)"
    ).fetchone()[0]
    symbols = conn.execute("SELECT COUNT(*) FROM stock_sync").fetchone()[0]
    detail: list[str] = []
    if no_bars:
        detail.append(
            "同步表有记录但无日线："
            + ", ".join(
                r[0]
                for r in conn.execute(
                    "SELECT s.symbol FROM stock_sync s "
                    "WHERE NOT EXISTS (SELECT 1 FROM daily_bar d WHERE d.symbol = s.symbol) LIMIT 8"
                )
            )
        )
    if no_meta:
        detail.append(
            "有日线但同步表无记录："
            + ", ".join(
                r[0]
                for r in conn.execute(
                    "SELECT d.symbol FROM (SELECT DISTINCT symbol FROM daily_bar) d "
                    "WHERE NOT EXISTS (SELECT 1 FROM stock_sync s WHERE s.symbol = d.symbol) LIMIT 8"
                )
            )
        )
    grade = OK if not detail else FAIL
    return grade, f"{_fmt(symbols)} 只，缺口 {no_bars} / {no_meta}", detail


def _check_factor_coverage(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """复权因子覆盖：空值必须为 0，且 adj_symbol / adj_event 与日线对得上。

    空因子不会报错，只会让收益率悄悄变成原始收益率——这是最危险的一类脏数据。
    """
    nulls, hfq_nulls, total = conn.execute(
        "SELECT SUM(CASE WHEN adj_factor IS NULL THEN 1 ELSE 0 END), "
        "       SUM(CASE WHEN hfq_close IS NULL THEN 1 ELSE 0 END), "
        "       COUNT(*) FROM daily_bar"
    ).fetchone()
    written = conn.execute("SELECT IFNULL(SUM(bars),0) FROM adj_symbol").fetchone()[0]
    points = conn.execute("SELECT IFNULL(SUM(points),0) FROM adj_symbol").fetchone()[0]
    events = conn.execute("SELECT COUNT(*) FROM adj_event").fetchone()[0]

    detail: list[str] = []
    if nulls:
        detail.append(f"{_fmt(int(nulls))} 行 adj_factor 为空")
    if hfq_nulls:
        detail.append(f"{_fmt(int(hfq_nulls))} 行 hfq_close 为空")
    if written != total:
        detail.append(f"adj_symbol.bars 合计 {_fmt(written)} ≠ 日线 {_fmt(total)}")
    if points != events:
        detail.append(f"adj_symbol.points 合计 {_fmt(points)} ≠ adj_event {_fmt(events)}")
    grade = OK if not detail else FAIL
    return grade, f"空值 {_fmt(int(nulls or 0))} / {_fmt(total)}，事件 {_fmt(events)} 个", detail


# ---------------------------------------------------------------------- #
# 准确性
# ---------------------------------------------------------------------- #
def _check_ohlc(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """开高低收关系：close 必须落在 [low, high]，open 同理，且 low > 0。"""
    modern, total, legacy_only = conn.execute(
        """
        SELECT SUM(CASE WHEN trade_date >= ? AND bad THEN 1 ELSE 0 END),
               SUM(CASE WHEN bad THEN 1 ELSE 0 END),
               SUM(CASE WHEN bad AND trade_date < ? THEN 1 ELSE 0 END)
        FROM (SELECT trade_date,
                     (high < low - 1e-9 OR close > high + 1e-6 OR close < low - 1e-6
                      OR open > high + 1e-6 OR open < low - 1e-6 OR low <= 0) AS bad
              FROM daily_bar)
        """,
        (MODERN_FROM, MODERN_FROM),
    ).fetchone()
    modern, total = int(modern or 0), int(total or 0)
    detail: list[str] = []
    if modern:
        for r in conn.execute(
            """
            SELECT symbol, trade_date, open, high, low, close FROM daily_bar
            WHERE trade_date >= ? AND (high < low - 1e-9 OR close > high + 1e-6
                  OR close < low - 1e-6 OR open > high + 1e-6 OR open < low - 1e-6 OR low <= 0)
            ORDER BY trade_date DESC LIMIT 5
            """,
            (MODERN_FROM,),
        ):
            detail.append(f"{r[0]} {r[1]} 开{r[2]} 高{r[3]} 低{r[4]} 收{r[5]}")
        return FAIL, f"{MODERN_FROM} 之后 {modern} 行非法", detail
    if total:
        detail.append(f"{total} 行全部在 {MODERN_FROM} 之前，属早期行情源的已知瑕疵")
        return WARN, f"近年 0 行，历史遗留 {total} 行", detail
    return OK, "0 行", detail


def _check_volume(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """成交量必须为正。0 或负只会是「停牌日也写进了 K 线」这一类错误。"""
    modern, total = conn.execute(
        "SELECT SUM(CASE WHEN trade_date >= ? THEN 1 ELSE 0 END), COUNT(*) "
        "FROM daily_bar WHERE volume IS NULL OR volume <= 0",
        (MODERN_FROM,),
    ).fetchone()
    modern, total = int(modern or 0), int(total or 0)
    detail: list[str] = []
    if modern:
        for r in conn.execute(
            "SELECT symbol, trade_date, volume, amount FROM daily_bar "
            "WHERE trade_date >= ? AND (volume IS NULL OR volume <= 0) "
            "ORDER BY trade_date DESC LIMIT 6",
            (MODERN_FROM,),
        ):
            detail.append(f"{r[0]} {r[1]} 量={r[2]} 额={r[3]}")
        detail.append("停牌日不应有 K 线；这类行会把换手率、量比算成 0")
        return WARN, f"近年 {modern} 行（合计 {total} 行）成交量为 0", detail
    if total:
        detail.append(f"{total} 行均在 {MODERN_FROM} 之前")
        return OK, f"近年 0 行，历史遗留 {total} 行", detail
    return OK, "0 行", detail


def _check_unit(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """成交量单位一致性：amt/vol 的量纲应该是「元/股」。

    一旦某只票的成交量按「手」记、其余按「股」记，这个比值会整体差 100 倍。
    用成交量加权均价（SUM/SUM）而不是逐行平均，避免小额成交把均价拉偏。
    """
    rows = conn.execute(
        "SELECT symbol, SUM(amount) / SUM(volume) AS px FROM daily_bar "
        "WHERE volume > 0 AND amount > 0 GROUP BY symbol"
    ).fetchall()
    prices = sorted(r[1] for r in rows if r[1])
    if not prices:
        return WARN, "无可用样本", ["没有同时具备成交额与成交量的行"]
    mid = prices[len(prices) // 2]
    lo, hi = 0.5, 5000.0
    outliers = [(r[0], round(r[1], 3)) for r in rows if r[1] and not (lo <= r[1] <= hi)]
    detail = [f"{s} 均价 {p}" for s, p in outliers[:8]]
    if outliers:
        detail.append(f"判据区间 [{lo}, {hi}] 元/股；越界通常意味着成交量单位不是「股」")
        return WARN, f"{len(outliers)} 只越界，全市场中位 {mid:.2f} 元", detail
    return OK, f"{_fmt(len(rows))} 只，中位 {mid:.2f} 元/股", detail


def _check_jumps(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """复权后不该凭空出现跳空。

    判据不是「有没有大涨大跌」（新股首日、退市整理、重组复牌本来就无涨跌停），
    而是「复权有没有把温和的行情放大」：原始收益与复权收益差超过 5 个百分点，
    说明因子在这一天错位了。
    """
    since = ctx["recent_from"]
    rows = conn.execute(
        """
        WITH recent AS (
            SELECT symbol, trade_date, close, hfq_close FROM daily_bar WHERE trade_date >= ?
        ), w AS (
            SELECT symbol, trade_date, close, hfq_close,
                   LAG(close) OVER (PARTITION BY symbol ORDER BY trade_date) AS pc,
                   LAG(hfq_close) OVER (PARTITION BY symbol ORDER BY trade_date) AS ph
            FROM recent
        )
        SELECT symbol, trade_date, hfq_close / ph, close / pc FROM w
        WHERE ph > 0 AND pc > 0 AND (hfq_close / ph > ? OR hfq_close / ph < ?)
        ORDER BY trade_date DESC
        """,
        (since, 1 + JUMP_LIMIT, 1 - JUMP_LIMIT),
    ).fetchall()
    suspicious = [r for r in rows if abs(r[2] - r[3]) > JUMP_TOLERANCE]
    detail: list[str] = []
    if suspicious:
        for r in suspicious[:8]:
            detail.append(
                f"{r[0]} {r[1]} 复权 {(r[2]-1)*100:+.1f}% / 原始 {(r[3]-1)*100:+.1f}%"
            )
        return FAIL, f"{len(suspicious)} 行复权后凭空跳空", detail
    real = [(r[0], r[1], r[3]) for r in rows]
    if real:
        detail.append(
            "以下为真实行情事件（原始价同步跳空），不扣分："
            + ", ".join(f"{s} {d} {(p-1)*100:+.0f}%" for s, d, p in real[:6])
        )
    return OK, f"{len(rows)} 行超阈值，全部有原始行情对应", detail


# ---------------------------------------------------------------------- #
# 一致性
# ---------------------------------------------------------------------- #
def _check_calendar(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """日线日期必须落在交易日的日历里。"""
    rows = conn.execute(
        "SELECT trade_date, COUNT(*) FROM daily_bar "
        "WHERE trade_date NOT IN (SELECT trade_date FROM trade_calendar WHERE is_open = 1) "
        "GROUP BY trade_date ORDER BY trade_date"
    ).fetchall()
    if not rows:
        return OK, "0 个非交易日", []
    detail = [f"{d} 有 {_fmt(n)} 行" for d, n in rows[:8]]
    return FAIL, f"{len(rows)} 个非交易日有数据", detail


def _check_hfq(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """后复权价 = 收盘价 × 因子，误差只允许来自两位小数舍入。

    容差取 max(0.005, 1e-6 × close)：0.005 是 ±0.005 的舍入上界，
    1e-6 是低价股乘大因子之后的浮点误差。
    """
    bad, total = conn.execute(
        """
        SELECT SUM(CASE WHEN bad THEN 1 ELSE 0 END), COUNT(*)
        FROM (SELECT ABS(hfq_close - close * adj_factor) > 0.005 + 1e-6 * ABS(close) AS bad
              FROM daily_bar WHERE hfq_close IS NOT NULL AND close IS NOT NULL
                AND adj_factor IS NOT NULL)
        """
    ).fetchone()
    bad, total = int(bad or 0), int(total or 0)
    if not bad:
        return OK, f"{_fmt(total)} 行全部吻合", []
    detail: list[str] = []
    for r in conn.execute(
        """
        SELECT symbol, trade_date, close, adj_factor, hfq_close FROM daily_bar
        WHERE hfq_close IS NOT NULL AND close IS NOT NULL AND adj_factor IS NOT NULL
          AND ABS(hfq_close - close * adj_factor) > 0.005 + 1e-6 * ABS(close)
        ORDER BY ABS(hfq_close - close * adj_factor) DESC LIMIT 6
        """
    ):
        detail.append(f"{r[0]} {r[1]} 收{r[2]} × {r[3]:.4f} = {r[2]*r[3]:.4f}，实为 {r[4]}")
    return FAIL, f"{_fmt(bad)} 行偏差超容差", detail


def _check_factor_events(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """日线上的因子变化日，必须与 event 表一一对应。

    这里刻意**不**断言「因子单调不减」：缩股（每 10 股缩为 3.3 股）和配股价
    高于市价都会让累计因子合法回落，例如 sz000887 在 2007-03-30 因子从 7.97
    降到 2.60——那天正是借壳重组复牌、股价从 3.83 跳到 11.14，两者相抵后
    后复权序列是连续的。早期版本把它当异常报出来，是判据本身错了。

    真正该盯的是「因子变了但事件表没记录」：那说明写因子时中断，或者事件点错位，
    回测里会在没有除权的日子凭空多出一段涨跌。
    """
    sample = int(ctx.get("sample") or 200)
    offset = int(ctx.get("sample_offset") or 0)
    symbols = [
        r[0]
        for r in conn.execute(
            "SELECT symbol FROM stock_sync ORDER BY id LIMIT ? OFFSET ?", (sample, offset)
        )
    ]
    missing: list[str] = []
    checked = 0
    for symbol in symbols:
        bars = [
            r
            for r in conn.execute(
                "SELECT trade_date, adj_factor FROM daily_bar "
                "WHERE symbol = ? AND adj_factor IS NOT NULL ORDER BY trade_date",
                (symbol,),
            )
        ]
        if len(bars) < 2:
            continue
        checked += 1
        events = sorted(
            r[0] for r in conn.execute("SELECT ex_date FROM adj_event WHERE symbol = ?", (symbol,))
        )
        gap: list[str] = []
        for i in range(1, len(bars)):
            if abs(bars[i][1] - bars[i - 1][1]) <= 1e-9:
                continue
            # 因子在第 i 根变化，就必须有事件落在 (上一根, 这一根] 之间。
            # 事件日当天可能停牌、没有 K 线（sz000001 的 2007-06-18 就是），
            # 所以判据是区间而不是日期相等。
            lo, hi = bars[i - 1][0], bars[i][0]
            k = bisect_right(events, hi)
            hit = k > 0 and events[k - 1] > lo
            if not hit:
                gap.append(f"{hi}（因子 {bars[i-1][1]:.4f} → {bars[i][1]:.4f}）")
        if gap:
            missing.append(f"{symbol} 因子变化但区间内无事件：{', '.join(gap[:3])}（共 {len(gap)} 处）")
    if missing:
        return FAIL, f"{len(missing)} / {checked} 只对不上", missing[:8]
    return OK, f"抽样 {checked} 只，变化日全部有事件", [f"抽样方式：按 id 取 {sample} 只（偏移 {offset}）"]


# ---------------------------------------------------------------------- #
# 新鲜度
# ---------------------------------------------------------------------- #
def _check_fresh(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """最新交易日是否有数据，以及当日覆盖了多少只。"""
    expected = ctx["expected_day"]
    if not expected:
        return WARN, "交易日历为空", ["先执行 python -m data calendar"]
    latest, n_latest = conn.execute(
        "SELECT MAX(trade_date), COUNT(*) FROM daily_bar WHERE trade_date = ?", (expected,)
    ).fetchone()
    n_latest = int(n_latest or 0)
    alive = conn.execute("SELECT COUNT(*) FROM stock_sync WHERE is_delisted = 0").fetchone()[0]
    coverage = n_latest / alive if alive else 0
    detail = [f"期望交易日 {expected}，当日 {_fmt(n_latest)} 只 / 非退市 {_fmt(alive)} 只"]
    if not latest:
        return FAIL, f"{expected} 无任何数据", detail
    if coverage < FRESH_COVERAGE:
        detail.append(f"覆盖率 {coverage:.1%} 低于 {FRESH_COVERAGE:.0%}，检查采集是否跑完")
        return WARN, f"{expected} 覆盖 {_fmt(n_latest)} 只（{coverage:.1%}）", detail
    return OK, f"{expected} 覆盖 {_fmt(n_latest)} 只（{coverage:.1%}）", detail


def _check_daily_cover(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """每个交易日的横截面厚度不能骤降。

    只看最新一天会漏掉「周三那天同步只跑了一半」这种情况——那天已经过去了，
    但选股、行业统计在那一周都会失真。这里拿最近 20 个交易日的中位数当基准。
    """
    rows = conn.execute(
        """
        SELECT trade_date, COUNT(*) n FROM daily_bar
        WHERE trade_date >= (
            SELECT trade_date FROM (
                SELECT DISTINCT trade_date FROM daily_bar ORDER BY trade_date DESC LIMIT 20
            ) ORDER BY trade_date LIMIT 1
        )
        GROUP BY trade_date ORDER BY trade_date
        """
    ).fetchall()
    if len(rows) < 5:
        return WARN, f"样本仅 {len(rows)} 天", ["历史太短，先跑几轮回补"]
    counts = sorted(r[1] for r in rows)
    mid = counts[len(counts) // 2]
    floor = mid * 0.95
    thin = [(d, n) for d, n in rows if n < floor]
    detail = [f"{d} 仅 {_fmt(n)} 只（基准 {_fmt(mid)}）" for d, n in thin[:6]]
    if thin:
        detail.append("这些日子要么没同步完，要么当天大面积停牌，两种都值得看一眼")
        return WARN, f"{len(thin)} / {len(rows)} 天横截面偏薄", detail
    return OK, f"最近 {len(rows)} 天日均 {_fmt(mid)} 只", detail


def _check_process(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """采集进程是否活着。心跳写盘间隔 20 秒，180 秒没更新就算掉线。"""
    state = _read_json(ctx["state_dir"] / "scheduler.json")
    if not state:
        return WARN, "无调度状态文件", ["采集进程从未以 serve 方式启动过"]
    beat = state.get("heartbeat") or ""
    pid = int(state.get("pid") or 0)
    detail = [f"pid {pid}，心跳 {beat or '—'}，cron {state.get('cron') or '—'}"]
    alive = _pid_alive(pid)
    age = None
    if beat:
        try:
            age = (datetime.now() - datetime.fromisoformat(beat)).total_seconds()
        except ValueError:
            age = None
    if not alive:
        detail.append(f"心跳停止于 {beat or '未知'}，进程已退出")
        return WARN, "采集进程未运行", detail
    if age is not None and age > HEARTBEAT_STALE * 3:
        detail.append(f"进程在但心跳已 {age/60:.0f} 分钟未更新，可能卡死")
        return FAIL, "采集进程心跳停滞", detail
    if age is not None and age > HEARTBEAT_STALE:
        return WARN, f"心跳 {age:.0f} 秒未更新", detail
    return OK, f"运行中，心跳 {age:.0f} 秒前" if age is not None else "运行中", detail


def _check_last_run(conn: Any, ctx: dict[str, Any]) -> tuple[str, str, list[str]]:
    """上一轮同步的记录是否收尾干净。"""
    row = conn.execute(
        "SELECT id, started_at, finished_at, symbols, bars_written, requests, status "
        "FROM sync_run ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return WARN, "没有运行记录", ["先跑一轮 python -m data once"]
    rid, started, finished, symbols, bars, requests, status = row
    if rid == ctx.get("current_run") and status == "running":
        # 体检在每轮同步收尾前跑，此时本轮自己还是 running，不该算异常
        return OK, f"本轮 #{rid} 正在执行", [f"已处理 {_fmt(symbols)} 只，写 {_fmt(bars)} 行"]
    detail = [
        f"#{rid} 触发于 {started}，处理 {_fmt(symbols)} 只，写 {_fmt(bars)} 行，请求 {_fmt(requests)} 次"
    ]
    if status == "running" and not finished:
        try:
            age = (datetime.now() - datetime.fromisoformat(started)).total_seconds()
        except (TypeError, ValueError):
            age = 0
        detail.append(f"状态仍是 running，已 {age/60:.0f} 分钟未收尾")
        if age > RUN_STALE:
            detail.append("超过 2 小时：进程大概率是被强杀，stop.py 或下一轮 serve 启动时会清理")
            return FAIL, f"#{rid} 卡在 running", detail
        return WARN, f"#{rid} 正在执行", detail
    if status in (OK, "empty"):
        return OK, f"#{rid} {status}，{_fmt(symbols)} 只 / {_fmt(bars)} 行", detail
    if status in ("interrupted", "blocked"):
        detail.append("中断原因见运行记录 detail 字段")
        return WARN, f"#{rid} {status}", detail
    return FAIL, f"#{rid} {status}", detail


# ---------------------------------------------------------------------- #
# 编排
# ---------------------------------------------------------------------- #
CHECKS: list[tuple[str, str, Callable[[Any, dict[str, Any]], tuple[str, str, list[str]]]]] = [
    ("完整性", "rows.meta", _check_rows_meta),
    ("完整性", "symbols.coverage", _check_symbol_coverage),
    ("完整性", "factor.coverage", _check_factor_coverage),
    ("准确性", "price.ohlc", _check_ohlc),
    ("准确性", "price.volume", _check_volume),
    ("准确性", "price.unit", _check_unit),
    ("准确性", "price.jump", _check_jumps),
    ("一致性", "calendar.dates", _check_calendar),
    ("一致性", "factor.hfq", _check_hfq),
    ("一致性", "factor.events", _check_factor_events),
    ("新鲜度", "bars.daily_cover", _check_daily_cover),
    ("新鲜度", "bars.fresh", _check_fresh),
    ("新鲜度", "sync.process", _check_process),
    ("新鲜度", "sync.last_run", _check_last_run),
]

TITLES = {
    "rows.meta": ("行数与元数据对账", "每票 COUNT(*) = loaded_bars，起止日 = daily_start / daily_end"),
    "symbols.coverage": ("标的覆盖", "同步表与日线表互为子集：缺口 0"),
    "factor.coverage": ("复权因子覆盖", "adj_factor / hfq_close 空值 0；三表行数与事件数相等"),
    "price.ohlc": ("开高低收关系", f"{MODERN_FROM} 之后 0 行；close∈[low,high]、open∈[low,high]、low>0"),
    "price.volume": ("成交量有效性", f"{MODERN_FROM} 之后 0 行 volume≤0（停牌不应有 K 线）"),
    "price.unit": ("成交量单位一致性", "每票 SUM(amount)/SUM(volume) 落在 [0.5, 5000] 元/股"),
    "price.jump": ("复权后跳空", f"近 250 交易日，复权与原始收益差 ≤ {JUMP_TOLERANCE*100:.0f} 个百分点"),
    "calendar.dates": ("交易日历一致性", "日线里的每个日期都在开市日历中"),
    "factor.hfq": ("后复权价一致性", "|hfq_close − close×factor| ≤ max(0.005, 1e-6×close)"),
    "factor.events": ("因子变化与事件表", "抽样的每个因子变化日，在 adj_event 里都有对应事件"),
    "bars.daily_cover": ("横截面厚度", "最近 20 个交易日，每天行数不低于中位数的 95%"),
    "bars.fresh": ("数据新鲜度", f"最新交易日 = 最近已收盘交易日，覆盖 ≥ {FRESH_COVERAGE:.0%}"),
    "sync.process": ("采集进程", f"心跳 ≤ {HEARTBEAT_STALE} 秒且 pid 存活"),
    "sync.last_run": ("上一轮运行", "status ∈ {ok, empty} 且已收尾"),
}


def run_health(
    store: Any,
    config: Any = None,
    *,
    sample: int = 200,
    sample_offset: int = 0,
    recent: int = 250,
    only: list[str] | None = None,
    current_run: int | None = None,
) -> HealthReport:
    """跑一遍体检。

    ``store`` 只需要一个 ``reader()``（``MetaStore`` 与 ``Store`` 都有）。
    ``config`` 缺省时用 ``Store`` 自带配置；都没有时新鲜度那两项会退化成 warn。
    """
    start = time.perf_counter()
    backend = str(getattr(store, "backend", "sqlite") or "sqlite").lower()
    if backend != "sqlite":
        # 体检是聚合 SQL，直接读 daily_bar 单表。Parquet 分片后端（S3 回退路径）
        # 下这张表是空的，继续跑只会把「没有数据」当成「数据有错」报出来。
        return HealthReport(
            generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            checks=[
                Check(
                    key="backend",
                    group="完整性",
                    title="存储后端",
                    standard="体检要求 storage=sqlite（单表才能做聚合校验）",
                    grade=WARN,
                    value=f"当前后端 {backend}，跳过体检",
                    detail=["把 var/config.json 的 storage 改成 sqlite 后重试"],
                )
            ],
        )

    conn = store.reader()
    root = Path(getattr(config, "root", None) or getattr(store, "root", ".") or ".")

    expected = _expected_day(conn, config) if config is not None else ""
    if not expected:
        row = conn.execute(
            "SELECT MAX(trade_date) FROM trade_calendar WHERE is_open = 1"
        ).fetchone()
        expected = row[0] if row and row[0] else ""

    days = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT trade_date FROM daily_bar ORDER BY trade_date DESC LIMIT ?", (recent,)
        )
    ]
    ctx: dict[str, Any] = {
        "expected_day": expected,
        "recent_from": days[-1] if days else "",
        "state_dir": (root / "state") if (root / "state").is_dir() else root,
        "sample": sample,
        "sample_offset": sample_offset,
        "current_run": current_run,
    }

    report = HealthReport(
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        expected_day=expected,
    )
    for group, key, fn in CHECKS:
        if only and key not in only:
            continue
        title, standard = TITLES[key]
        t0 = time.perf_counter()
        check = Check(key=key, group=group, title=title, standard=standard)
        try:
            grade, value, detail = fn(conn, ctx)
            check.grade, check.value, check.detail = grade, value, detail
        except Exception as exc:  # noqa: BLE001 - 单项失败不能拖垮整份体检
            check.grade = FAIL
            check.value = f"{type(exc).__name__}: {exc}"
        check.ms = int((time.perf_counter() - t0) * 1000)
        report.checks.append(check)

    report.elapsed_ms = int((time.perf_counter() - start) * 1000)
    return report


def save_report(report: HealthReport, path: Path) -> Path:
    """落盘成 JSON，供页面 / 排查时直接看。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return path


def render(report: HealthReport, verbose: bool = True) -> str:
    """终端输出。按组打印，异常项展开明细。"""
    out: list[str] = []
    group = ""
    for check in report.checks:
        if check.group != group:
            group = check.group
            out.append(f"\n── {group} " + "─" * max(0, 56 - len(group) * 2))
        out.append("  " + check.line() + f"   ({check.ms} ms)")
        if verbose and check.grade != OK:
            for line in check.detail[:6]:
                out.append(f"        · {line}")
    out.append("")
    out.append(f"体检结论：{report.summary()}（耗时 {report.elapsed_ms/1000:.1f}s）")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    """``python -m data.health`` 直接可用，参数与 ``python -m data health`` 一致。"""
    from data.cli import main as cli_main

    return cli_main(["health", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
