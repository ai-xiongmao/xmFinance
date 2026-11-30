"""AKShare 同步数据的只读 Web API。

挂载在 ``/api/ak`` 下，供前端「AKShare 数据」与「同步任务」两个页签使用。
所有查询都走 ``PRAGMA query_only=ON``，不会在页面浏览过程中改动数据。

约定
----
* 数据库不存在时不要偷偷创建：返回 ``available=false`` 或 503，让页面提示
  「先执行 python run_sync.py init」，避免一个 GET 请求产出半成品目录。
* ``stock_sync`` 的 ``symbol``（``sh600000``）是主键，``code`` 只是展示用，
  两者不能混用——``000001`` 在沪深两市是不同标的。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import APIRouter, HTTPException, Query, Request

from api.deps import get_config
from api.services.ak_meta import (
    config_payload as _config_payload,
    last_run as _last_run,
    one as _one,
    open_ro as _ro,
    progress as _progress,
    rows as _rows,
    scalar as _scalar,
    task_payload as _task_payload,
)
from data.core.config import SyncConfig
from data.store import Store

router = APIRouter()

SYMBOL_COLUMNS = (
    "id", "symbol", "code", "market", "sec_type", "name", "list_date",
    "is_delisted", "delist_date", "daily_start", "daily_end", "cursor_date",
    "remaining_days", "loaded_bars", "status", "is_completed", "volume_unit",
    "source", "retry_count", "last_error", "last_sync_at", "created_at", "updated_at",
)


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _config(request: Request) -> SyncConfig:
    """取配置（统一走 deps，测试可覆盖 ``app.state.ak_root``）。"""
    return get_config(request)



def _require_db(config: SyncConfig) -> Path:
    db = config.db_path
    if not db.is_file():
        raise HTTPException(
            status_code=503,
            detail=f"AKShare 数据库不存在：{db}，请先执行 python run_sync.py init",
        )
    return db





_STORE_CACHE: dict[str, Store] = {}


def _store(config: SyncConfig) -> Store:
    """按配置取存储门面（进程内复用，避免每个请求都执行建表语句）。"""
    key = f"{config.db_path}|{config.storage}"
    store = _STORE_CACHE.get(key)
    if store is None:
        store = Store.from_config(config)
        _STORE_CACHE[key] = store
    return store


def _plain(value: Any) -> Any:
    """把 numpy / pandas 标量转成可 JSON 序列化的原生类型。"""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return None if value != value else value  # NaN → None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            return value.item()
        except (ValueError, AttributeError):
            return None
    return value


def _frame_rows(frame: "pd.DataFrame") -> list[dict[str, Any]]:
    return [{k: _plain(v) for k, v in record.items()} for record in frame.to_dict("records")]






# --------------------------------------------------------------------------- #
# 概览
# --------------------------------------------------------------------------- #
@router.get("/overview", summary="AKShare 数据与任务总览")
def overview(request: Request) -> dict[str, Any]:
    config = _config(request)
    payload: dict[str, Any] = {
        "available": False,
        "config": _config_payload(config),
        "task": _task_payload(config, None),
        "counts": {"symbols": 0, "completed": 0, "pending": 0,
                   "no_data": 0, "errors": 0, "bars": 0},
        "calendar": {"start": None, "end": None, "days": 0,
                     "latest_trade_day": None, "next_trade_day": None},
        "bars": {"start": None, "end": None, "symbols": 0},
        "db": {"path": str(config.db_path), "size_mb": None},
    }
    db = config.db_path
    if not db.is_file():
        return payload

    payload["available"] = True
    payload["db"]["size_mb"] = round(db.stat().st_size / 1024 / 1024, 2)
    today = date.today().isoformat()

    with _ro(db) as conn:
        counts = {
            "symbols": _scalar(conn, "SELECT COUNT(*) FROM stock_sync") or 0,
            "completed": _scalar(conn, "SELECT COUNT(*) FROM stock_sync WHERE is_completed=1") or 0,
            "pending": _scalar(conn, "SELECT COUNT(*) FROM stock_sync WHERE is_completed=0") or 0,
            "no_data": _scalar(conn, "SELECT COUNT(*) FROM stock_sync WHERE status='no_data'") or 0,
            "errors": _scalar(conn, "SELECT COUNT(*) FROM stock_sync WHERE status='error'") or 0,
        }
        stats = _store(config).bar_stats()
        counts["bars"] = stats["rows"]
        payload["counts"] = counts
        payload["calendar"] = {
            "start": _scalar(conn, "SELECT MIN(trade_date) FROM trade_calendar WHERE is_open=1"),
            "end": _scalar(conn, "SELECT MAX(trade_date) FROM trade_calendar WHERE is_open=1"),
            "days": _scalar(conn, "SELECT COUNT(*) FROM trade_calendar WHERE is_open=1") or 0,
            "latest_trade_day": _scalar(
                conn,
                "SELECT MAX(trade_date) FROM trade_calendar WHERE is_open=1 AND trade_date<=?",
                [today],
            ),
            "next_trade_day": _scalar(
                conn,
                "SELECT MIN(trade_date) FROM trade_calendar WHERE is_open=1 AND trade_date>?",
                [today],
            ),
        }
        payload["bars"] = {
            "start": stats["start"],
            "end": stats["end"],
            "symbols": stats["symbols"],
            "rows": stats["rows"],
            "partitions": stats["partitions"],
            "size_mb": round(stats["bytes"] / 1024 / 1024, 2),
        }
        payload["task"] = _task_payload(config, conn)
    return payload


# --------------------------------------------------------------------------- #
# 同步表
# --------------------------------------------------------------------------- #
@router.get("/symbols", summary="股票同步信息表")
def symbols(
    request: Request,
    keyword: str | None = Query(None, description="代码/名称/拼音（名称前缀匹配）"),
    sec_type: str | None = Query(None, pattern="^(index|stock)$"),
    market: str | None = Query(None, pattern="^(sh|sz|bj)$"),
    status: str | None = Query(None, description="done/syncing/pending/error/no_data/completed/incomplete"),
    limit: int = Query(500, ge=1, le=6000),
    offset: int = Query(0, ge=0),
    order: str = Query("id", pattern="^(id|remaining|code)$"),
) -> dict[str, Any]:
    config = _config(request)
    db = _require_db(config)

    where: list[str] = []
    args: list[Any] = []
    if keyword:
        like = f"%{keyword.strip()}%"
        where.append("(code LIKE ? OR name LIKE ? OR symbol LIKE ?)")
        args += [like, like, like]
    if sec_type:
        where.append("sec_type=?")
        args.append(sec_type)
    if market:
        where.append("market=?")
        args.append(market)
    if status == "completed":
        where.append("is_completed=1")
    elif status == "incomplete":
        where.append("is_completed=0")
    elif status:
        where.append("status=?")
        args.append(status)

    clause = f"WHERE {' AND '.join(where)}" if where else ""
    order_sql = {
        "id": "ORDER BY id",
        "remaining": "ORDER BY is_completed, remaining_days DESC, id",
        "code": "ORDER BY sec_type, market, code",
    }[order]

    with _ro(db) as conn:
        total = _scalar(conn, f"SELECT COUNT(*) FROM stock_sync {clause}", args) or 0
        rows = _rows(
            conn,
            f"SELECT {','.join(SYMBOL_COLUMNS)} FROM stock_sync {clause} "
            f"{order_sql} LIMIT ? OFFSET ?",
            args + [limit, offset],
        )
        summary = {
            "symbols": _scalar(conn, "SELECT COUNT(*) FROM stock_sync") or 0,
            "completed": _scalar(conn, "SELECT COUNT(*) FROM stock_sync WHERE is_completed=1") or 0,
            "incomplete": _scalar(conn, "SELECT COUNT(*) FROM stock_sync WHERE is_completed=0") or 0,
            "errors": _scalar(conn, "SELECT COUNT(*) FROM stock_sync WHERE status='error'") or 0,
            "bars": 0,
        }
    summary["bars"] = _store(config).bar_stats()["rows"]

    for row in rows:
        row["progress"] = _progress(row)
        row["is_delisted"] = bool(row.get("is_delisted"))
        row["is_completed"] = bool(row.get("is_completed"))
    return {"total": total, "count": len(rows), "summary": summary, "items": rows}


# --------------------------------------------------------------------------- #
# 日线
# --------------------------------------------------------------------------- #
def _tdx_compare(client: Any, symbol: str, bars: list[dict[str, Any]]) -> dict[str, Any]:
    """与通达信同标的收盘价做一次抽样比对。

    两边数据源不同（AKShare 走新浪/东财，通达信走本地 .day），长期存在个别
    交易日差异，这里只给出「最近一个共同交易日」的偏差，用于快速判断单位、
    复权是否弄混（例如指数成交量一个用「手」一个用「股」，会差 100 倍）。
    """
    if client is None:
        return {"available": False, "reason": "通达信数据未就绪"}
    if not bars:
        return {"available": False, "reason": "本地无数据"}
    try:
        frame, _meta = client.kline(symbol, freq="day", adjust="none", limit=10)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": str(exc)}
    if frame is None or frame.empty:
        return {"available": False, "reason": "通达信无该证券日线"}

    tdx = {
        row.datetime.strftime("%Y-%m-%d"): float(row.close)
        for row in frame.itertuples(index=False)
    }
    ak = {row["trade_date"]: row for row in bars}
    shared = sorted(set(tdx) & set(ak))
    if not shared:
        return {
            "available": True,
            "matched": False,
            "tdx_last_date": max(tdx),
            "tdx_last_close": round(tdx[max(tdx)], 4),
        }

    day = shared[-1]
    ak_close = float(ak[day]["close"])
    tdx_close = tdx[day]
    diff = ak_close - tdx_close
    return {
        "available": True,
        "matched": True,
        "date": day,
        "ak_close": round(ak_close, 4),
        "tdx_close": round(tdx_close, 4),
        "diff": round(diff, 4),
        "diff_pct": round(diff / tdx_close * 100, 4) if tdx_close else None,
        "shared_days": len(shared),
    }


@router.get("/bars/{symbol}", summary="已同步的日线")
def bars(
    request: Request,
    symbol: str,
    limit: int = Query(1500, ge=1, le=20000, description="只保留最近 N 根，0 表示全部"),
    start: str | None = Query(None),
    end: str | None = Query(None),
) -> dict[str, Any]:
    config = _config(request)
    db = _require_db(config)
    symbol = symbol.lower()

    with _ro(db) as conn:
        info = _one(
            conn,
            f"SELECT {','.join(SYMBOL_COLUMNS)} FROM stock_sync WHERE symbol=?",
            [symbol],
        )
    if info is None:
        raise HTTPException(status_code=404, detail=f"同步表中没有 {symbol}")

    # 日线走存储门面：Parquet 分片或 SQLite 由配置决定，本层不关心
    frame = _store(config).bars(symbol, start=start, end=end, limit=limit or None)
    rows = _frame_rows(frame)

    info["is_delisted"] = bool(info.get("is_delisted"))
    info["is_completed"] = bool(info.get("is_completed"))
    info["progress"] = _progress(info)
    # 早期入库的指数行没有写 volume_unit；AKShare 返回的成交量一律是「股」
    info["volume_unit"] = info.get("volume_unit") or "股"

    client = getattr(request.app.state, "client", None)
    return {
        "meta": info,
        "count": len(rows),
        "bars": rows,
        "tdx": _tdx_compare(client, symbol, rows),
    }


# --------------------------------------------------------------------------- #
# 运行记录
# --------------------------------------------------------------------------- #
@router.get("/runs", summary="最近的同步运行记录")
def runs(request: Request, limit: int = Query(12, ge=1, le=100)) -> dict[str, Any]:
    config = _config(request)
    db = _require_db(config)
    with _ro(db) as conn:
        items = _rows(conn, "SELECT * FROM sync_run ORDER BY id DESC LIMIT ?", [limit])
    return {"count": len(items), "items": items}


@router.get("/health", summary="最近一次数据体检结果")
def health(request: Request) -> dict[str, Any]:
    """读 ``state/health.json``。

    体检由同步轮次自动触发（每轮结束跑一次），也可以手动
    ``python -m data health``。这里只把结果端出去，不实时计算——
    一次完整体检要读全表约 1 分钟，不该由 GET 请求承担。
    """
    config = _config(request)
    path = config.state_dir / "health.json"
    if not path.is_file():
        return {
            "available": False,
            "hint": "还没有体检记录，执行 python -m data health",
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"体检结果读取失败：{exc}") from exc
    return {"available": True, **payload}


@router.get("/indicators", summary="backtrader 指标目录")
def indicators() -> dict[str, Any]:
    """读 ``data/backtest/indicators_catalog.json``。

    指标目录是静态数据（由 ``python -m data.backtest.gen_indicators`` 生成），
    供前端「指标目录」页与后续策略配置使用。这里直接读文件返回，不做计算。
    """
    path = Path(__file__).resolve().parents[2] / "data" / "backtest" / "indicators_catalog.json"
    if not path.is_file():
        raise HTTPException(
            status_code=500,
            detail="指标目录未生成，执行 python -m data.backtest.gen_indicators",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"指标目录读取失败：{exc}") from exc
    return payload
