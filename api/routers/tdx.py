"""API 路由。"""

from __future__ import annotations

from datetime import date
from typing import Annotated

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from api.deps import ClientDep

from api.schemas.tdx import (
    AdjustLiteral,
    Bar,
    BlockDetailResponse,
    BlockInfoModel,
    BlockListResponse,
    FreqLiteral,
    HealthResponse,
    KlineMeta,
    KlineResponse,
    MarketLiteral,
    MinuteMeta,
    MinuteResponse,
    SecurityDetail,
    SecurityItem,
    SecurityListResponse,
    SnapshotItem,
    SnapshotResponse,
    TypeLiteral,
    XdxrItem,
    XdxrResponse,
)
from data.tdx.client import TdxClient
from data.tdx.exceptions import DataFileMissing, SymbolError, TdxError

router = APIRouter()

SymbolPath = Annotated[str, Path(description="证券代码，如 600000 / sh600000 / 600000.SH")]


def _handle(exc: Exception) -> HTTPException:
    if isinstance(exc, DataFileMissing):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, SymbolError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, TdxError):
        return HTTPException(status_code=500, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


def _bars(frame: pd.DataFrame) -> list[Bar]:
    """DataFrame → Bar 列表（显式转换成 Python 原生类型）。"""
    return [
        Bar(
            datetime=row.datetime,
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            amount=float(row.amount),
            volume=int(row.volume),
        )
        for row in frame.itertuples(index=False)
    ]


def _to_builtin(record: dict) -> dict:
    """把 numpy 标量转换为 Python 原生类型，便于 pydantic 校验。"""
    output = {}
    for key, value in record.items():
        if hasattr(value, "item"):
            output[key] = value.item()
        else:
            output[key] = value
    return output


# --------------------------------------------------------------------------- #
# 健康检查
# --------------------------------------------------------------------------- #
@router.get("/health", response_model=HealthResponse, summary="健康检查")
def health(client: ClientDep) -> HealthResponse:
    """返回目录状态、各市场数据覆盖情况、最新交易日。"""
    try:
        return HealthResponse(**client.health())
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


# --------------------------------------------------------------------------- #
# 证券主表
# --------------------------------------------------------------------------- #
@router.get("/securities", response_model=SecurityListResponse, summary="证券列表/搜索")
def securities(
    client: ClientDep,
    keyword: str | None = Query(None, description="代码、名称或拼音首字母"),
    market: MarketLiteral | None = Query(None, description="sh / sz / bj"),
    sec_type: TypeLiteral | None = Query(None, alias="type", description="证券类型"),
    only_local: bool = Query(False, description="只看本地有日线数据的证券"),
    limit: int = Query(100, ge=1, le=5000),
    offset: int = Query(0, ge=0),
) -> SecurityListResponse:
    records, total = client.securities(
        keyword=keyword,
        market=market,
        sec_type=sec_type,
        only_local=only_local,
        limit=limit,
        offset=offset,
    )
    items = [SecurityItem(**_to_builtin(item)) for item in records]
    return SecurityListResponse(total=total, count=len(items), items=items)


@router.get("/securities/{symbol}", response_model=SecurityDetail, summary="证券详情")
def security(
    client: ClientDep,
    symbol: SymbolPath,
    market: MarketLiteral | None = Query(None, description="强制指定市场"),
) -> SecurityDetail:
    try:
        record = client.security(symbol, market=market)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return SecurityDetail(**_to_builtin(record))


# --------------------------------------------------------------------------- #
# K 线
# --------------------------------------------------------------------------- #
@router.get("/kline/{symbol}", response_model=KlineResponse, summary="K 线（日/周/月）")
def kline(
    client: ClientDep,
    symbol: SymbolPath,
    freq: FreqLiteral = Query("day", description="day/week/month/quarter/year"),
    adjust: AdjustLiteral = Query("none", description="none/qfq（前复权）/hfq（后复权）"),
    start: date | None = Query(None, description="起始日期（含）"),
    end: date | None = Query(None, description="结束日期（含）"),
    limit: int | None = Query(None, ge=1, le=20000, description="只保留最近 N 根"),
    market: MarketLiteral | None = Query(None, description="强制指定市场"),
) -> KlineResponse:
    try:
        frame, meta = client.kline(
            symbol, freq=freq, start=start, end=end, limit=limit, adjust=adjust, market=market
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return KlineResponse(meta=KlineMeta(**meta), bars=_bars(frame))


@router.get("/minute/{symbol}", response_model=MinuteResponse, summary="分钟线")
def minute(
    client: ClientDep,
    symbol: SymbolPath,
    freq: int = Query(1, description="1 或 5"),
    start: date | None = Query(None),
    end: date | None = Query(None),
    limit: int | None = Query(None, ge=1, le=50000),
    market: MarketLiteral | None = Query(None),
) -> MinuteResponse:
    if freq not in (1, 5):
        raise HTTPException(status_code=400, detail="freq 只支持 1 或 5")
    try:
        frame, meta = client.minute_bars(
            symbol, freq=freq, start=start, end=end, limit=limit, market=market
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return MinuteResponse(meta=MinuteMeta(**meta), bars=_bars(frame))


# --------------------------------------------------------------------------- #
# 快照
# --------------------------------------------------------------------------- #
@router.get("/snapshot", response_model=SnapshotResponse, summary="全市场最新快照")
def snapshot(
    client: ClientDep,
    market: MarketLiteral | None = Query(None),
    sec_type: TypeLiteral | None = Query(None, alias="type"),
    only_latest: bool = Query(False, description="只返回最新交易日的记录，剔除停牌/退市"),
    force: bool = Query(False, description="跳过缓存，重新扫描全市场日线"),
    limit: int | None = Query(None, ge=1, le=20000),
) -> SnapshotResponse:
    try:
        rows = client.snapshot(market=market, sec_type=sec_type, force=force)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    trade_day = max((row["datetime"] for row in rows), default=None)
    if only_latest and trade_day is not None:
        rows = [row for row in rows if row["datetime"] == trade_day]
    if limit:
        rows = rows[:limit]

    items = [SnapshotItem(**_to_builtin(row)) for row in rows]
    return SnapshotResponse(
        count=len(items),
        trade_day=trade_day.date().isoformat() if trade_day else None,
        items=items,
    )


# --------------------------------------------------------------------------- #
# 板块
# --------------------------------------------------------------------------- #
@router.get("/blocks", response_model=BlockListResponse, summary="板块列表")
def blocks(
    client: ClientDep,
    source: str | None = Query(None, description="custom（自定义）/ hq_cache"),
) -> BlockListResponse:
    try:
        items = [BlockInfoModel(**_to_builtin(item)) for item in client.blocks(source=source)]
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return BlockListResponse(total=len(items), count=len(items), items=items)


@router.get("/blocks/{name}", response_model=BlockDetailResponse, summary="板块成分")
def block_detail(
    client: ClientDep,
    name: str = Path(description="板块名称（中文需 URL 编码）"),
    source: str | None = Query(None),
) -> BlockDetailResponse:
    try:
        info, members = client.block_members(name, source=source)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return BlockDetailResponse(
        block=BlockInfoModel(**_to_builtin(info)),
        members=[_to_builtin(m) for m in members],
    )


# --------------------------------------------------------------------------- #
# 除权除息
# --------------------------------------------------------------------------- #
@router.get("/xdxr/{symbol}", response_model=XdxrResponse, summary="除权除息明细")
def xdxr(
    client: ClientDep,
    symbol: SymbolPath,
    market: MarketLiteral | None = Query(None),
) -> XdxrResponse:
    try:
        items = client.xdxr(symbol, market=market)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return XdxrResponse(
        symbol=symbol,
        count=len(items),
        items=[XdxrItem(**_to_builtin(item)) for item in items],
    )
