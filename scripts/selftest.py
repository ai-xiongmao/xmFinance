"""自检脚本：逐项读取真实通达信数据并打印结果。

用法::

    .venv\\Scripts\\python.exe scripts/selftest.py
    .venv\\Scripts\\python.exe scripts/selftest.py --full   # 含全市场快照（约 8 秒）

退出码 0 表示全部通过。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd  # noqa: E402

from data.tdx import TdxClient  # noqa: E402

SAMPLE = "600000"
PASS, FAIL = "  [OK]  ", "  [FAIL]"


class Reporter:
    def __init__(self) -> None:
        self.failures = 0

    def section(self, title: str) -> None:
        print(f"\n=== {title} " + "=" * max(0, 60 - len(title)))

    def check(self, label: str, fn) -> object:
        start = time.perf_counter()
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            print(f"{FAIL} {label}: {type(exc).__name__}: {exc}")
            return None
        elapsed = (time.perf_counter() - start) * 1000
        print(f"{PASS} {label}  ({elapsed:.0f} ms)")
        return value


def main() -> int:
    parser = argparse.ArgumentParser(description="本地行情 自检")
    parser.add_argument("--tdx-dir", default=None, help="通达信安装目录")
    parser.add_argument("--symbol", default=SAMPLE, help="用于验证的证券代码")
    parser.add_argument("--full", action="store_true", help="包含全市场快照（较慢）")
    args = parser.parse_args()

    report = Reporter()
    client = TdxClient(tdx_dir=args.tdx_dir)

    report.section("目录与只读保护")
    print(f"  通达信目录: {client.paths.root}")
    for key, value in client.paths.status().items():
        print(f"    {key:24} {value}")

    def guard() -> str:
        path = client.paths.daily_file("sh", "600000")
        assert path is not None
        for mode in ("wb", "ab", "r+b"):
            try:
                client.paths.open_binary(path, mode)
            except PermissionError:
                continue
            raise AssertionError(f"{mode} 模式未被拦截")
        return "wb/ab/r+b 均被拒绝"

    print(f"{PASS} 写模式拦截: {report.check('只读守卫', guard)}")

    report.section("日线")
    frame = report.check(f"{args.symbol} 最近 5 根", lambda: client.kline(args.symbol, limit=5)[0])
    if isinstance(frame, pd.DataFrame):
        print(frame.to_string(index=False, float_format=lambda v: f"{v:.3f}"))

    full = report.check(f"{args.symbol} 全量", lambda: client.kline(args.symbol)[1])
    if full:
        print(f"    共 {full['count']} 根: {full['start'][:10]} ~ {full['end'][:10]}")

    report.section("分钟线")
    for freq in (1, 5):
        bars = report.check(f"{freq} 分钟线最近 3 根", lambda f=freq: client.minute_bars(args.symbol, freq=f, limit=3)[0])
        if isinstance(bars, pd.DataFrame):
            print(bars.to_string(index=False, float_format=lambda v: f"{v:.2f}"))

    report.section("周线 / 月线")
    for freq in ("week", "month"):
        data = report.check(f"{freq} 最近 4 根", lambda f=freq: client.kline(args.symbol, freq=f, limit=4)[0])
        if isinstance(data, pd.DataFrame):
            print(data.to_string(index=False, float_format=lambda v: f"{v:.2f}"))

    report.section("复权")
    xdxr = report.check(f"{args.symbol} 除权除息", lambda: client.xdxr(args.symbol))
    if xdxr:
        print(f"    共 {len(xdxr)} 次，最近三次：")
        for item in xdxr[-3:]:
            print(
                f"      {item['date']}  每股分红 {item['dividend']:.3f} 元"
                f"（每10股 {item['dividend_per_10']:.2f} 元）"
                f"  每股送转 {item['songzhuan']:.2f} 股"
                f"  每股配股 {item['peigu']:.2f} 股  配股价 {item['peigujia']:.2f}"
            )

    def compare() -> pd.DataFrame:
        raw = client.kline(args.symbol, limit=3)[0]
        qfq = client.kline(args.symbol, adjust="qfq", limit=3)[0]
        hfq = client.kline(args.symbol, adjust="hfq", limit=3)[0]
        return pd.DataFrame(
            {
                "datetime": raw["datetime"].dt.date,
                "原始收盘": raw["close"],
                "前复权": qfq["close"],
                "后复权": hfq["close"],
            }
        )

    table = report.check("前复权 / 后复权对比", compare)
    if isinstance(table, pd.DataFrame):
        print(table.to_string(index=False, float_format=lambda v: f"{v:.3f}"))

    report.section("证券主表")
    securities = report.check(
        "关键字搜索「浦发」", lambda: client.securities(keyword="浦发", limit=5)[0]
    )
    if securities:
        for row in securities:
            print(f"    {row['symbol']}  {row['name']:<10} {row['type_label']:<4} 本地日线={row['has_day']}")

    detail = report.check("证券详情 sh600000", lambda: client.security("sh600000"))
    if detail:
        print(
            f"    {detail['name']}  类型={detail['type_label']}  "
            f"日线 {detail['day_records']} 根 ({detail['first_day']} ~ {detail['last_day']})  "
            f"行业={detail.get('tdx_industry')}"
        )

    report.section("板块")
    blocks = report.check("板块清单", lambda: client.blocks())
    if blocks:
        custom = [b for b in blocks if b["source"] == "custom"]
        print(f"    共 {len(blocks)} 个板块，其中自定义 {len(custom)} 个")
        for block in sorted(blocks, key=lambda b: -b["count"])[:5]:
            print(f"    {block['name']:<14} {block['count']:>5} 只  ({block['file'].split(chr(92))[-1]})")

    members = report.check("板块成分「融资融券」", lambda: client.block_members("融资融券")[1])
    if members:
        print(f"    前 5 只: " + ", ".join(f"{m['symbol']}/{m['name']}" for m in members[:5]))

    report.section("健康检查")
    health = report.check("health()", client.health)
    if health:
        print(f"    最新交易日: {health['latest_trade_day']}")
        for market, info in health["markets"].items():
            print(
                f"    {market}: 证券 {info['securities']:>6}  日线 {info['with_day']:>5}  "
                f"1分钟 {info['with_min1']:>5}  5分钟 {info['with_min5']:>5}"
            )

    if args.full:
        report.section("全市场快照")
        rows = report.check("snapshot()", lambda: client.snapshot())
        if rows:
            print(f"    共 {len(rows)} 条，最近交易日 {rows[0]['datetime'].date()}")
            for row in rows[:3]:
                print(
                    f"    {row['symbol']} {row['name']:<8} 收 {row['close']:>9.3f} "
                    f"涨跌 {row['change_pct']:>7.2f}%"
                )

    print("\n" + "-" * 64)
    if report.failures:
        print(f"自检完成：{report.failures} 项失败")
        return 1
    print("自检完成：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
