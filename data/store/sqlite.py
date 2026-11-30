"""元数据 SQLite：交易日历、股票同步信息表、运行日志。

日线明细已迁到 :mod:`data.store.parquet`（按 ``symbol/year`` 分片），本模块只保留
「行数少、需要事务与唯一约束」的元数据表。原 ``daily_bar`` 表定义仍在，
用于迁移前的数据源与 ``storage=sqlite`` 回滚路径，方法统一加 ``sqlite_`` 前缀。

设计取舍
--------
* 开启 WAL + busy_timeout：定时任务写库的同时，API 只读查询不会被锁住。
* 所有写入都是 ``ON CONFLICT DO UPDATE``，重复跑同一天不会产生重复行，
  也能把「盘中脏数据」用收盘后的正确值覆盖掉。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

import pandas as pd

# 日线表单独抽出：全量导入时先建表灌数据、最后统一建索引，
# 否则 1781 万行要在三棵 B 树上逐行维护，导入时间翻倍。
BARS_TABLE = """
CREATE TABLE IF NOT EXISTS daily_bar (
    symbol       TEXT    NOT NULL,
    trade_date   TEXT    NOT NULL,
    open         REAL,
    high         REAL,
    low          REAL,
    close        REAL,
    volume       INTEGER,
    amount       REAL,
    adj_factor   REAL,
    hfq_close    REAL,
    volume_unit  TEXT,
    source       TEXT,
    fetched_at   TEXT,
    PRIMARY KEY (symbol, trade_date)
);
"""

# 索引按实测的查询形态建，不是拍脑袋加：
#   * 主键索引 (symbol, trade_date)：单标的时序，点查后顺序扫，免排序
#   * idx_daily_bar_date (trade_date)：某日全市场横截面
#   * idx_daily_bar_cover (trade_date, symbol, close, volume, amount)：横截面的**覆盖**索引
#     覆盖索引让横截面从 58ms 降到 11ms（免回表）——选股每天要跑一次，这是 S2 达标的关键；
#     顺带把「全市场区间统计」从 48s 降到 0.7s。代价是 +800MB 磁盘。
BARS_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_daily_bar_date ON daily_bar (trade_date);
CREATE INDEX IF NOT EXISTS idx_daily_bar_cover
    ON daily_bar (trade_date, symbol, close, volume, amount);
"""

# 复权因子以「事件点」存储，不是每行一个数——5322 只票 × 几十个除权日，
# 事件表只有十几万行，增量更新时只需补新事件，日线表按阶梯函数套用即可。
ADJ_TABLE = """
CREATE TABLE IF NOT EXISTS adj_event (
    symbol   TEXT NOT NULL,
    ex_date  TEXT NOT NULL,     -- 该因子生效的起始日（除权日）
    factor   REAL NOT NULL,     -- 后复权乘数：hfq_close = close × factor
    PRIMARY KEY (symbol, ex_date)
) WITHOUT ROWID;

-- 每只票的因子来源与回填进度：bars=0 表示已取到因子但还没回写日线表
CREATE TABLE IF NOT EXISTS adj_symbol (
    symbol     TEXT PRIMARY KEY,
    source     TEXT,            -- sina / gbbq / flat
    points     INTEGER,         -- 事件点个数
    bars       INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    note       TEXT
);
"""

SCHEMA = f"""
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS trade_calendar (
    trade_date TEXT PRIMARY KEY,
    is_open    INTEGER NOT NULL DEFAULT 1
);

{BARS_TABLE}
{BARS_INDEXES}

{ADJ_TABLE}

-- 股票同步信息表
CREATE TABLE IF NOT EXISTS stock_sync (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol         TEXT    NOT NULL UNIQUE,   -- sh000001，市场前缀 + 6 位代码
    code           TEXT    NOT NULL,          -- 000001
    market         TEXT    NOT NULL,          -- sh / sz / bj
    sec_type       TEXT    NOT NULL,          -- index / stock
    name           TEXT,
    list_date      TEXT,                      -- 上市时间
    is_delisted    INTEGER NOT NULL DEFAULT 0,-- 是否退市
    delist_date    TEXT,                      -- 退市时间
    daily_start    TEXT,                      -- 日线开始时间（已落库最早）
    daily_end      TEXT,                      -- 日线结束时间（已落库最新）
    cursor_date    TEXT,                      -- 倒序游标：下一个待同步交易日
    remaining_days INTEGER,                   -- 剩余未同步交易日数
    loaded_bars    INTEGER NOT NULL DEFAULT 0,-- 实际入库根数
    status         TEXT    NOT NULL DEFAULT 'pending',
    is_completed   INTEGER NOT NULL DEFAULT 0,-- 是否同步完成
    volume_unit    TEXT,
    source         TEXT,
    retry_count    INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT,
    last_sync_at   TEXT,
    created_at     TEXT,
    updated_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_sync_status ON stock_sync (status, is_completed);
CREATE INDEX IF NOT EXISTS idx_sync_type   ON stock_sync (sec_type, market);

CREATE TABLE IF NOT EXISTS sync_run (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT,
    finished_at   TEXT,
    trigger       TEXT,
    symbols       INTEGER DEFAULT 0,
    bars_written  INTEGER DEFAULT 0,
    requests      INTEGER DEFAULT 0,
    status        TEXT,
    detail        TEXT
);
"""

STATUS_PENDING = "pending"
STATUS_SYNCING = "syncing"
STATUS_DONE = "done"
STATUS_ERROR = "error"
STATUS_NO_DATA = "no_data"


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


class MetaStore:
    """元数据库门面。所有读写都经过这里，便于统一事务与类型转换。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reader(self) -> sqlite3.Connection:
        """**只读查询**用的线程内复用连接。

        每次 ``connect()`` 都要重新打开文件、重建页缓存。单条 SQL 无感，
        但「某日全市场横截面」要读 5000 行、扫 30 年回放 2500 次时，这个固定开销
        会从 12ms/次 涨到 44ms/次。SQLite 允许并发读，连接按线程复用即可。

        只用于 SELECT：不提交事务、不持有写锁，因此不会挡住同步进程写库。
        """
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA cache_size=-65536")      # 64MB 页缓存
            conn.execute("PRAGMA mmap_size=268435456")    # 256MB 内存映射
            self._local.conn = conn
        return conn

    # ------------------------------------------------------------------ #
    # 交易日历
    # ------------------------------------------------------------------ #
    def save_calendar(self, dates: Iterable[str]) -> int:
        rows = [(d, 1) for d in dates]
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO trade_calendar (trade_date, is_open) VALUES (?, ?) "
                "ON CONFLICT(trade_date) DO UPDATE SET is_open=excluded.is_open",
                rows,
            )
        return len(rows)

    def trading_days(self, start: str | None = None, end: str | None = None) -> list[str]:
        sql = "SELECT trade_date FROM trade_calendar WHERE is_open=1"
        args: list[Any] = []
        if start:
            sql += " AND trade_date >= ?"
            args.append(start)
        if end:
            sql += " AND trade_date <= ?"
            args.append(end)
        sql += " ORDER BY trade_date"
        with self.connect() as conn:
            return [r["trade_date"] for r in conn.execute(sql, args)]

    def calendar_range(self) -> tuple[str | None, str | None, int]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MIN(trade_date) a, MAX(trade_date) b, COUNT(*) c "
                "FROM trade_calendar WHERE is_open=1"
            ).fetchone()
        return row["a"], row["b"], row["c"]

    # ------------------------------------------------------------------ #
    # 日线明细
    # ------------------------------------------------------------------ #
    def sqlite_upsert_bars(self, rows: Sequence[tuple]) -> int:
        """旧路径：日线写 SQLite（仅迁移与回滚使用）。

        rows: (symbol, trade_date, open, high, low, close, volume, amount,
        adj_factor, hfq_close, volume_unit, source, fetched_at)
        """
        if not rows:
            return 0
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO daily_bar
                    (symbol, trade_date, open, high, low, close, volume, amount,
                     adj_factor, hfq_close, volume_unit, source, fetched_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(symbol, trade_date) DO UPDATE SET
                    open=excluded.open, high=excluded.high, low=excluded.low,
                    close=excluded.close, volume=excluded.volume,
                    amount=COALESCE(excluded.amount, daily_bar.amount),
                    volume_unit=excluded.volume_unit, source=excluded.source,
                    fetched_at=excluded.fetched_at
                """,
                rows,
            )
        return len(rows)

    def sqlite_bars(self, symbol: str, start: str | None = None, end: str | None = None,
                    limit: int | None = None) -> pd.DataFrame:
        """旧路径：按标的一次性读日线（仅迁移与回滚使用）。"""
        sql = "SELECT * FROM daily_bar WHERE symbol=?"
        args: list[Any] = [symbol]
        if start:
            sql += " AND trade_date >= ?"
            args.append(start)
        if end:
            sql += " AND trade_date <= ?"
            args.append(end)
        sql += " ORDER BY trade_date"
        if limit:
            # 取最近 N 根
            sql = (
                "SELECT * FROM (" + sql.replace("ORDER BY trade_date", "ORDER BY trade_date DESC")
                + f" LIMIT {int(limit)}) ORDER BY trade_date"
            )
        return pd.read_sql_query(sql, self.reader(), params=args)

    def sqlite_bar_range(self, symbol: str) -> tuple[str | None, str | None, int]:
        row = self.reader().execute(
            "SELECT MIN(trade_date) a, MAX(trade_date) b, COUNT(*) c "
            "FROM daily_bar WHERE symbol=?",
            (symbol,),
        ).fetchone()
        return row["a"], row["b"], row["c"]

    def sqlite_cross_section(
        self, trade_date: str, columns: Sequence[str] = ("symbol", "close", "volume", "amount")
    ) -> pd.DataFrame:
        """某一天的全市场横截面（选股的基本动作）。

        ``idx_daily_bar_cover (trade_date, symbol, close, volume, amount)`` 正好覆盖
        这三个字段，只需扫一天那段索引：实测 11ms（4961 行），走普通索引则要 1.7 秒。
        加了此处未覆盖的列（如 ``open``）会退化成回表，所以默认只取这三列。
        """
        cols = ",".join(columns)
        return pd.read_sql_query(
            f"SELECT {cols} FROM daily_bar WHERE trade_date=? ORDER BY symbol",
            self.reader(),
            params=[trade_date],
        )

    # ------------------------------------------------------------------ #
    # 复权因子：事件点 + 回填
    # ------------------------------------------------------------------ #
    def replace_adj_points(self, symbol: str, points: Sequence[tuple[str, float]],
                           source: str, note: str | None = None) -> None:
        """整体替换一只票的因子事件点（已回写的行数不清零，避免重复写）。"""
        rows = [(symbol, str(d), float(f)) for d, f in points]
        with self.connect() as conn:
            conn.execute("DELETE FROM adj_event WHERE symbol=?", (symbol,))
            conn.executemany("INSERT OR REPLACE INTO adj_event VALUES (?,?,?)", rows)
            conn.execute(
                "INSERT INTO adj_symbol (symbol, source, points, bars, updated_at, note) "
                "VALUES (?,?,?,0,?,?) "
                "ON CONFLICT(symbol) DO UPDATE SET source=excluded.source, "
                "points=excluded.points, updated_at=excluded.updated_at, note=excluded.note",
                (symbol, source, len(rows), now_iso(), note),
            )

    def adj_points(self, symbol: str) -> list[tuple[str, float]]:
        rows = self.reader().execute(
            "SELECT ex_date, factor FROM adj_event WHERE symbol=? ORDER BY ex_date", (symbol,)
        ).fetchall()
        return [(r["ex_date"], float(r["factor"])) for r in rows]

    def adj_symbols(self, need_write: bool = False) -> list[str]:
        """取过因子（或待回写）的标的清单。"""
        sql = "SELECT symbol FROM adj_symbol"
        if need_write:
            sql += " WHERE bars=0"
        return [r["symbol"] for r in self.reader().execute(sql + " ORDER BY symbol")]

    def bar_dates_and_close(self, symbol: str) -> tuple[list[str], list[float | None]]:
        rows = self.reader().execute(
            "SELECT trade_date, close FROM daily_bar WHERE symbol=? ORDER BY trade_date",
            (symbol,),
        ).fetchall()
        return [r["trade_date"] for r in rows], [r["close"] for r in rows]

    def update_bar_factors(self, symbol: str,
                          rows: Sequence[tuple[float | None, float | None, str, str]],
                          commit_every: int = 20000) -> int:
        """批量回写 ``adj_factor`` / ``hfq_close``。

        只动这两列，且它们不在任何索引里 —— 写入时不需要维护 B 树，
        实测 2 万行/秒（1781 万行约 14 分钟）。分批提交避免长事务把 WAL 撑大。
        """
        sql = "UPDATE daily_bar SET adj_factor=?, hfq_close=? WHERE symbol=? AND trade_date=?"
        written = 0
        with self.connect() as conn:
            for i in range(0, len(rows), commit_every):
                chunk = rows[i:i + commit_every]
                conn.executemany(sql, chunk)
                conn.commit()
                written += len(chunk)
            conn.execute("UPDATE adj_symbol SET bars=?, updated_at=? WHERE symbol=?",
                         (written, now_iso(), symbol))
        return written

    def mark_adj_written(self, symbol: str, bars: int) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE adj_symbol SET bars=?, updated_at=? WHERE symbol=?",
                         (bars, now_iso(), symbol))

    def symbols_with_null_factor(self) -> list[str]:
        """日线里 ``adj_factor`` 仍为空的标的（增量回填用）。

        ``adj_factor`` 不在任何索引里，这条 SQL 要全表扫一遍，实测十几秒；
        只给命令行回填用，不要放进请求路径。
        """
        return [r[0] for r in self.reader().execute(
            "SELECT DISTINCT symbol FROM daily_bar WHERE adj_factor IS NULL ORDER BY symbol"
        ).fetchall()]

    def adj_summary(self) -> dict[str, Any]:
        """回填进度：按来源计数、待回写数、日线里仍为空的因子行数。"""
        conn = self.reader()
        by_source = {r["source"]: r["n"] for r in conn.execute(
            "SELECT source, COUNT(*) n FROM adj_symbol GROUP BY source")}
        pending = conn.execute("SELECT COUNT(*) FROM adj_symbol WHERE bars=0").fetchone()[0]
        no_points = conn.execute("SELECT COUNT(*) FROM adj_symbol WHERE points=0").fetchone()[0]
        null_rows = conn.execute(
            "SELECT COUNT(*) FROM daily_bar WHERE adj_factor IS NULL"
        ).fetchone()[0]
        return {
            "symbols": sum(by_source.values()),
            "by_source": by_source,
            "pending_write": int(pending),
            "flat_symbols": int(no_points),
            "null_rows": int(null_rows),
        }

    # ------------------------------------------------------------------ #
    # 同步表
    # ------------------------------------------------------------------ #
    # 非空列的初始值：只在 INSERT 时兜底，更新时不会把已有值冲掉
    _NOT_NULL_DEFAULTS = {
        "is_delisted": 0,
        "loaded_bars": 0,
        "status": STATUS_PENDING,
        "is_completed": 0,
    }

    def upsert_symbol(self, record: dict[str, Any]) -> int:
        """新增或更新一条证券记录，返回主键 id。

        只更新调用方显式给出的字段（None 视为「不修改」），因此拿
        ``{"symbol": ..., "status": "pending"}`` 调用不会覆盖已有的行数与游标。
        """
        provided = {k: v for k, v in record.items() if v is not None}
        if "symbol" not in provided:
            raise ValueError("upsert_symbol 必须提供 symbol")

        columns = list(provided)
        values = list(provided.values())
        for col, default in self._NOT_NULL_DEFAULTS.items():
            if col not in provided:
                columns.append(col)
                values.append(default)

        placeholders = ",".join("?" for _ in columns)
        update_cols = [c for c in columns if c != "symbol"]
        updates = ",".join(f"{c}=COALESCE(excluded.{c}, stock_sync.{c})" for c in update_cols)
        sql = (
            f"INSERT INTO stock_sync ({','.join(columns)}, created_at, updated_at) "
            f"VALUES ({placeholders}, ?, ?) "
            f"ON CONFLICT(symbol) DO UPDATE SET {updates}, updated_at=excluded.updated_at"
        )
        with self.connect() as conn:
            conn.execute(sql, values + [now_iso(), now_iso()])
            row = conn.execute(
                "SELECT id FROM stock_sync WHERE symbol=?", (record["symbol"],)
            ).fetchone()
        return int(row["id"])

    def upsert_symbols(self, records: list[dict[str, Any]]) -> int:
        """批量写入证券清单（单事务）。

        全市场 5000+ 只时逐条 upsert 要几千次建连与提交，实测会拖到无法接受，
        所以这里拆成「新记录批量 INSERT + 老记录批量 UPDATE 基础字段」。
        更新只覆盖名称/上市日/退市状态，不会动游标与完成标记。
        """
        if not records:
            return 0

        existing = self.existing_symbols()
        fresh = [r for r in records if r["symbol"] not in existing]
        old = [r for r in records if r["symbol"] in existing]

        insert_cols = [
            "symbol", "code", "market", "sec_type", "name", "list_date",
            "is_delisted", "delist_date", "status", "loaded_bars", "is_completed",
        ]
        inserts: list[list[Any]] = []
        for rec in fresh:
            row = []
            for col in insert_cols:
                value = rec.get(col)
                if value is None and col in self._NOT_NULL_DEFAULTS:
                    value = self._NOT_NULL_DEFAULTS[col]
                row.append(value)
            inserts.append(row)

        stamp = now_iso()
        updates = [
            (
                r.get("name"), r.get("list_date"), r.get("is_delisted"),
                r.get("delist_date"), r.get("sec_type"), stamp, r["symbol"],
            )
            for r in old
        ]

        with self.connect() as conn:
            if inserts:
                conn.executemany(
                    f"INSERT INTO stock_sync ({','.join(insert_cols)}, created_at, updated_at) "
                    f"VALUES ({','.join('?' for _ in insert_cols)}, ?, ?) "
                    f"ON CONFLICT(symbol) DO NOTHING",
                    [row + [stamp, stamp] for row in inserts],
                )
            if updates:
                conn.executemany(
                    "UPDATE stock_sync SET "
                    "name=COALESCE(?, name), list_date=COALESCE(?, list_date), "
                    "is_delisted=COALESCE(?, is_delisted), delist_date=COALESCE(?, delist_date), "
                    "sec_type=COALESCE(?, sec_type), updated_at=? WHERE symbol=?",
                    updates,
                )
        return len(records)

    def update_symbol(self, symbol: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now_iso()
        sets = ",".join(f"{k}=?" for k in fields)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE stock_sync SET {sets} WHERE symbol=?",
                list(fields.values()) + [symbol],
            )

    def touch_symbols(self, symbols: Sequence[str], at: str | None = None) -> int:
        """批量刷新 ``last_sync_at``。

        增量轮要把 5000+ 只「已追平」的票都记一次「今天检查过」。逐只用
        ``update_symbol`` 就是 5000 多次事务，实测把一轮从 3 分钟拖到 6 分半；
        这里按 500 一批提交，开销降到可忽略。
        """
        if not symbols:
            return 0
        stamp = at or now_iso()
        done = 0
        with self.connect() as conn:
            for i in range(0, len(symbols), 500):
                chunk = list(symbols[i : i + 500])
                marks = ",".join("?" * len(chunk))
                conn.execute(
                    f"UPDATE stock_sync SET last_sync_at=? WHERE symbol IN ({marks})",
                    [stamp, *chunk],
                )
                done += len(chunk)
        return done

    def get_symbol(self, symbol: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM stock_sync WHERE symbol=?", (symbol,)
            ).fetchone()
        return dict(row) if row else None

    def existing_symbols(self) -> set[str]:
        """一次性取出已有 symbol，批量建表时避免逐条查库。"""
        with self.connect() as conn:
            return {r["symbol"] for r in conn.execute("SELECT symbol FROM stock_sync")}

    def list_symbols(self, sec_type: str | None = None, only_pending: bool = False,
                     limit: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM stock_sync WHERE 1=1"
        args: list[Any] = []
        if sec_type:
            sql += " AND sec_type=?"
            args.append(sec_type)
        if only_pending:
            sql += " AND is_completed=0 AND status<>'no_data'"
        # 未完成的优先、剩余天数多的优先，保证倒序补历史时先推进最落后的
        sql += " ORDER BY is_completed, remaining_days DESC, id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def sync_table(self) -> pd.DataFrame:
        with self.connect() as conn:
            return pd.read_sql_query("SELECT * FROM stock_sync ORDER BY sec_type, market, code", conn)

    def counts(self, include_bars: bool = True) -> dict[str, int]:
        """元数据计数。

        ``include_bars=False`` 时跳过 ``daily_bar`` 的 COUNT——Parquet 后端下这个表
        是空的，SQLite 后端下它有 1781 万行（一次 COUNT 约 1.8 秒），两种情况都该由
        :class:`data.store.Store` 用自己的廉价入口补上。
        """
        with self.connect() as conn:
            def one(sql: str) -> int:
                return int(conn.execute(sql).fetchone()[0])

            result = {
                "symbols": one("SELECT COUNT(*) FROM stock_sync"),
                "completed": one("SELECT COUNT(*) FROM stock_sync WHERE is_completed=1"),
                "pending": one("SELECT COUNT(*) FROM stock_sync WHERE is_completed=0"),
                "no_data": one("SELECT COUNT(*) FROM stock_sync WHERE status='no_data'"),
                "errors": one("SELECT COUNT(*) FROM stock_sync WHERE status='error'"),
            }
            result["bars"] = one("SELECT COUNT(*) FROM daily_bar") if include_bars else 0
            return result

    # ------------------------------------------------------------------ #
    # 运行日志
    # ------------------------------------------------------------------ #
    def start_run(self, trigger: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO sync_run (started_at, trigger, status) VALUES (?,?,?)",
                (now_iso(), trigger, "running"),
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, **fields: Any) -> None:
        fields["finished_at"] = now_iso()
        sets = ",".join(f"{k}=?" for k in fields)
        with self.connect() as conn:
            conn.execute(f"UPDATE sync_run SET {sets} WHERE id=?", list(fields.values()) + [run_id])

    def recent_runs(self, limit: int = 10) -> pd.DataFrame:
        with self.connect() as conn:
            return pd.read_sql_query(
                "SELECT * FROM sync_run ORDER BY id DESC LIMIT ?", conn, params=[limit]
            )

    def finish_stale_runs(self, note: str = "进程异常退出，本轮未正常收尾") -> int:
        """把上次被强杀残留的 ``running`` 记录收尾。

        不处理的话，页面的「最近执行结果」会永远停在「执行中」，看起来像卡死。
        """
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE sync_run SET status='interrupted', finished_at=?, "
                "detail=COALESCE(detail, ?) WHERE status='running' AND finished_at IS NULL",
                (now_iso(), note),
            )
            return int(cur.rowcount or 0)
