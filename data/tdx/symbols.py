"""证券代码解析与市场推断。

支持多种写法：

===================  ==========================
写法                  解析结果
===================  ==========================
``600000``            ``sh600000``（按规则推断）
``sh600000``          ``sh600000``
``SH600000``          ``sh600000``
``600000.SH``         ``sh600000``
``sh.600000``         ``sh600000``
``000001``            ``sz000001``（平安银行）
``sh000001``          ``sh000001``（上证指数）
===================  ==========================
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from data.tdx.constants import MARKETS
from data.tdx.exceptions import SymbolError

_CODE_RE = re.compile(r"^\d{6}$")
_PREFIX_RE = re.compile(r"^(sh|sz|bj)[.\-_]?(\d{6})$", re.IGNORECASE)
_SUFFIX_RE = re.compile(r"^(\d{6})[.\-_](sh|sz|bj)$", re.IGNORECASE)


@dataclass(frozen=True, order=True)
class Symbol:
    """规范化的证券标识。"""

    market: str
    code: str

    def __str__(self) -> str:  # pragma: no cover - 简单拼接
        return f"{self.market}{self.code}"

    @property
    def display(self) -> str:
        return f"{self.market.upper()}{self.code}"


def infer_market(code: str) -> str:
    """按代码规则推断市场，无法判断时抛 ``SymbolError``。"""
    if not _CODE_RE.match(code):
        raise SymbolError(f"证券代码必须是 6 位数字: {code!r}")

    head3, head2, head1 = code[:3], code[:2], code[:1]

    # 上交所：指数 000/999/88x、股票 6xx/900、基金 5xx、债券 01x/1xx/204
    if head3 == "999" or head3 in {"880", "881", "882", "883", "884", "885", "886", "887", "888"}:
        return "sh"
    if head1 == "6" or head3 == "900":
        return "sh"
    if head1 == "5":
        return "sh"
    if head2 in {"01", "02"} or head3 in {"100", "110", "111", "112", "113", "118", "120",
                                        "122", "124", "127", "132", "134", "136", "140",
                                        "143", "145", "147", "163", "175", "188", "204"}:
        return "sh"

    # 北交所：43x/83x/87x/92x/899，以及 8 开头的定转
    if head2 in {"43", "83", "87", "92", "81", "82"} or head3 == "899" or head1 == "8":
        return "bj"
    if head1 == "4":
        return "bj"

    # 深交所：00x/30x 股票、15x/16x/18x 基金、11x/12x 债券、39x 指数
    if head2 in {"00", "30", "15", "16", "18", "11", "12", "39", "20", "08", "10"}:
        return "sz"
    if head1 in {"0", "1", "2", "3"}:
        return "sz"

    raise SymbolError(f"无法推断市场: {code!r}")


def parse_symbol(raw: str, market: str | None = None) -> Symbol:
    """把任意写法的代码解析为 :class:`Symbol`。

    Args:
        raw: 原始代码字符串。
        market: 显式市场（``sh``/``sz``/``bj``），优先级高于代码内的前缀/后缀。
    """
    if raw is None or not str(raw).strip():
        raise SymbolError("证券代码不能为空")

    text = str(raw).strip().replace(" ", "")

    # 纯数字：600000 或已带前缀的 6 位（如 880515 仍按规则推断）
    if _CODE_RE.match(text):
        code = text
        mkt = (market or infer_market(code)).lower()
    else:
        match = _PREFIX_RE.match(text)
        if match:
            mkt, code = match.group(1).lower(), match.group(2)
        else:
            match = _SUFFIX_RE.match(text)
            if not match:
                raise SymbolError(f"无法解析证券代码: {raw!r}")
            code, mkt = match.group(1), match.group(2).lower()

    if market:
        mkt = market.lower()
    if mkt not in MARKETS:
        raise SymbolError(f"不支持的市场: {mkt!r}")
    return Symbol(market=mkt, code=code)


def format_symbol(symbol: Symbol | str) -> str:
    """规范化为 ``sh600000`` 形式。"""
    if isinstance(symbol, Symbol):
        return str(symbol)
    return str(parse_symbol(symbol))
