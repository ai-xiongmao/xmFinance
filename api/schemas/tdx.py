"""API 请求/响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class Bar(BaseModel):
    """一根 K 线。"""

    datetime: datetime
    open: float
    high: float
    low: float
    close: float
    amount: float
    volume: int


class KlineMeta(BaseModel):
    symbol: str
    code: str
    market: str
    market_label: str | None = None
    freq: str
    adjust: str
    count: int
    start: str | None = None
    end: str | None = None
    adjust_events: int = 0


class KlineResponse(BaseModel):
    meta: KlineMeta
    bars: list[Bar]


class MinuteMeta(BaseModel):
    symbol: str
    code: str
    market: str
    freq: str
    count: int
    start: str | None = None
    end: str | None = None


class MinuteResponse(BaseModel):
    meta: MinuteMeta
    bars: list[Bar]


class SecurityItem(BaseModel):
    symbol: str
    code: str
    market: str
    market_label: str | None = None
    name: str = ""
    pinyin: str = ""
    type: str = "other"
    type_label: str = ""
    has_day: bool = False
    has_min1: bool = False
    has_min5: bool = False


class SecurityListResponse(BaseModel):
    total: int
    count: int
    items: list[SecurityItem]


class SecurityDetail(BaseModel):
    symbol: str
    code: str
    market: str
    market_label: str | None = None
    name: str = ""
    pinyin: str = ""
    type: str = "other"
    type_label: str = ""
    has_day: bool = False
    has_min1: bool = False
    has_min5: bool = False
    day_records: int = 0
    first_day: str | None = None
    last_day: str | None = None
    tdx_industry: str | None = None
    csrc_industry: str | None = None


class BlockInfoModel(BaseModel):
    name: str
    source: str
    file: str
    count: int
    header: str = ""
    updated_at: str | None = None


class BlockListResponse(BaseModel):
    total: int
    count: int
    items: list[BlockInfoModel]


class BlockMember(BaseModel):
    symbol: str
    code: str
    market: str
    market_label: str | None = None
    name: str = ""


class BlockDetailResponse(BaseModel):
    block: BlockInfoModel
    members: list[BlockMember]


class SnapshotItem(BaseModel):
    symbol: str
    code: str
    market: str
    market_label: str | None = None
    name: str = ""
    type: str = "other"
    type_label: str = ""
    datetime: datetime
    open: float
    high: float
    low: float
    close: float
    amount: float
    volume: int
    prev_close: float
    change: float
    change_pct: float | None = None


class SnapshotResponse(BaseModel):
    count: int
    trade_day: str | None = None
    items: list[SnapshotItem]


class XdxrItem(BaseModel):
    date: str = Field(description="除权除息日")
    dividend: float = Field(description="每股分红（元/股）")
    songzhuan: float = Field(description="每股送转股（股/股）")
    peigu: float = Field(description="每股配股（股/股）")
    peigujia: float = Field(description="配股价（元/股）")
    dividend_per_10: float = Field(description="每 10 股分红（元），便于直接展示")


class XdxrResponse(BaseModel):
    symbol: str
    count: int
    items: list[XdxrItem]


class HealthResponse(BaseModel):
    status: str
    tdx: dict[str, Any]
    markets: dict[str, dict[str, int]]
    latest_trade_day: str | None = None
    gbbq: dict[str, Any]
    blocks: int


FreqLiteral = Literal["day", "week", "month", "quarter", "year"]
AdjustLiteral = Literal["none", "qfq", "hfq"]
TypeLiteral = Literal["stock", "index", "fund", "bond", "other"]
MarketLiteral = Literal["sh", "sz", "bj"]
