"""生成 backtrader 指标目录的结构化 JSON 数据。

运行方式::

    .venv\\Scripts\\python.exe -m data.backtest.gen_indicators

输出 ``data/backtest/indicators_catalog.json``，供前端策略配置页与后续选因使用。

数据源是已安装的 backtrader（``backtrader.indicators`` 包）。识别「独立指标」的
规则：类定义在 ``backtrader.indicators`` 包内、继承 ``Indicator``、带非空 ``alias``
（alias[0] 即短名/规范名），并排除基类与包装类（Envelope / Oscillator 等派生）。
分类按定义它的源文件归类。
"""

from __future__ import annotations

import inspect
import json
from collections import defaultdict
from pathlib import Path

import backtrader.indicators as ind
from backtrader import Indicator

OUT = Path(__file__).resolve().parent / "indicators_catalog.json"

# 文件名 → 展示用分类
_CATEGORY = {
    "sma": "均线",
    "ema": "均线",
    "smma": "均线",
    "wma": "均线",
    "dema": "均线",
    "hma": "均线",
    "dma": "均线",
    "kama": "均线",
    "zlema": "均线",
    "zlind": "均线",
    "mabase": "均线",
    "macd": "趋势",
    "momentum": "动量",
    "roc": "动量",
    "percentchange": "动量",
    "percentrank": "动量",
    "rmi": "动量",
    "trix": "动量",
    "tsi": "动量",
    "kst": "动量",
    "prettygoodoscillator": "动量",
    "dpo": "动量",
    "rsi": "振荡器",
    "stochastic": "振荡器",
    "cci": "振荡器",
    "williams": "振荡器",
    "ultimateoscillator": "振荡器",
    "awesomeoscillator": "振荡器",
    "accdecoscillator": "振荡器",
    "priceoscillator": "振荡器",
    "dv2": "成交量",
    "obv": "成交量",
    "adi": "成交量",
    "atr": "波动",
    "bollinger": "波动",
    "deviation": "波动",
    "hurst": "波动",
    "envelope": "通道",
    "pivotpoint": "枢轴",
    "ichimoku": "形态",
    "heikinashi": "形态",
    "aroon": "趋势",
    "directionalmove": "趋势",
    "adx": "趋势",
    "psar": "趋势",
    "vortex": "趋势",
    "crossover": "信号",
    "basicops": "算子",
    "ols": "统计",
    "hadelta": "成交量",
    "oscillator": "振荡器",
}

# 基类 / 包装类：不算独立指标
_SKIP_BASES = {
    "Indicator", "OperationN", "PeriodN", "ApplyN", "BaseApplyN", "ReduceN",
    "AllN", "AnyN", "SumN", "MaxN", "MinN", "CointN",
    "FindFirstIndex", "FindFirstIndexHighest", "FindFirstIndexLowest",
    "FindLastIndex", "FindLastIndexHighest", "FindLastIndexLowest",
    "Average", "OscillatorMixIn", "Oscillator", "MovingAverageBase",
    "NonZeroDifference", "UpDay", "DownDay", "UpDayBool", "DownDayBool",
    "TrueHigh", "TrueLow", "UpMove", "DownMove", "movav", "newcls",
    "haD", "haDelta", "OLS_BetaN", "OLS_Slope_InterceptN", "OLS_TransformationN",
    "AbsolutePriceOscillator", "AccDeOsc", "SMAOscillator", "SMAOsc",
    "EMAOscillator", "EMAOsc", "WMAOscillator", "WMAOsc",
    "DEMAOscillator", "DEMAOsc", "TEMAOscillator", "TEMAOsc",
    "HMAOscillator", "HMAOsc", "DMAOscillator", "DMAOsc",
    "KAMAOscillator", "KAMAOsc", "ZLEMAOscillator", "ZLEMAOsc",
    "ZLIndOscillator", "ZLIndOsc", "SMMAEnvelope", "SMMAOsc",
    "AroonOscillator", "AroonOsc", "AroonUpDownOscillator", "AroonUpDownOsc",
    "AwesomeOscillator", "AwesomeOsc", "PrettyGoodOscillator", "PrettyGoodOsc",
    "PercPriceOsc", "PercPriceOscShort", "PercentagePriceOscillator",
    "PercentagePriceOscillatorShort", "MomentumOscillator", "MomentumOsc",
    "AccelerationDecelerationOscillator",
}


def _doc_first_line(cls) -> str:
    doc = inspect.getdoc(cls) or ""
    for line in doc.splitlines():
        line = line.strip()
        if line and not line.startswith(("Formula", "See also", "http", "...")):
            return line
    return ""


def _lines(cls) -> list[str]:
    try:
        return list(cls.lines._getlines())
    except Exception:
        return []


def _params(cls) -> dict[str, object]:
    try:
        raw = {k: v for k, v in cls.params._getitems()}
    except Exception:
        return {}
    # 把不可 JSON 序列化的值（如 MetaMovAvBase 等元类）转成简洁字符串
    out: dict[str, object] = {}
    for k, v in raw.items():
        if isinstance(v, (str, int, float, bool, type(None), list, tuple, dict)):
            out[k] = v
        elif isinstance(v, type):
            # 元类（如 MovingAverageSimple）→ 取类名，去掉冗长模块路径
            out[k] = v.__name__
        else:
            out[k] = repr(v)
    return out


def collect() -> list[dict]:
    """收集去重后的独立指标目录。"""
    catalog: list[dict] = []
    seen: set[str] = set()

    for name in dir(ind):
        if name.startswith("_"):
            continue
        obj = getattr(ind, name)
        if not (inspect.isclass(obj) and issubclass(obj, Indicator)):
            continue
        if "backtrader.indicators" not in obj.__module__:
            continue
        if name in _SKIP_BASES:
            continue

        # 别名子类：backtrader 用 alias 机制动态生成子类（SMA/BBands/StochasticSlow
        # 都是「主类的别名子类」，其父类带 alias）。跳过，避免同一指标被重复收集。
        parent_alias = getattr(obj.__bases__[0], "alias", ()) if obj.__bases__ else ()
        if parent_alias:
            continue

        modfile = obj.__module__.split(".")[-1]
        # envelope / oscillator 两个模块是「均线自动生成的通道/振荡包装」，不是独立指标
        if modfile in ("envelope", "oscillator"):
            continue

        alias = getattr(obj, "alias", ()) or ()
        # 主名用类名（如 BollingerBands / Stochastic），别名含 alias 短名（BBands /
        # StochasticSlow），用户可按任意名字检索。
        short = obj.__name__

        # 去重：同一主类的多个长别名（MovingAverageSimple / SimpleMovingAverage）
        # 只保留主类那个
        if short in seen:
            continue
        seen.add(short)

        catalog.append(
            {
                "name": short,
                "aliases": [a for a in alias if isinstance(a, str)],
                "category": _CATEGORY.get(modfile, "其它"),
                "module": modfile,
                "params": _params(obj),
                "lines": _lines(obj),
                "doc": _doc_first_line(obj),
            }
        )

    # 按分类 + 名字排序
    catalog.sort(key=lambda d: (d["category"], d["name"]))
    return catalog


def main() -> None:
    catalog = collect()
    total = sum(1 + len(x["aliases"]) for x in catalog)
    payload = {
        "source": "backtrader",
        "version": __import__("backtrader").__version__,
        "count": len(catalog),          # 主指标数（一个指标一条记录）
        "count_with_aliases": total,    # 含别名短名的可检索名字总数
        "indicators": catalog,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已生成 {len(catalog)} 个主指标（含别名共 {total} 个名字）→ {OUT}")


if __name__ == "__main__":
    main()
