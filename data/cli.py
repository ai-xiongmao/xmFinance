"""命令行入口。"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time

import pandas as pd

from data.core.config import SyncConfig
from data.akshare.lock import RunLock, lock_file
from data.akshare.manual import UNLIMITED_PER_RUN, estimate_total, stop_flag, write_manual
from data.akshare.scheduler import build_syncer, register_task, serve
from data.akshare.state import now_iso
from data.store import Store

# 要求里的 8 个必需字段 + 几个排障用的辅助字段
SYNC_COLUMNS = {
    "id": "id",
    "code": "代码",
    "name": "名称",
    "list_date": "上市时间",
    "is_delisted": "是否退市",
    "delist_date": "退市时间",
    "daily_start": "日线开始",
    "daily_end": "日线结束",
    "remaining_days": "剩余天数",
    "is_completed": "已完成",
    "sec_type": "类型",
    "loaded_bars": "行数",
    "status": "状态",
    "last_sync_at": "最近同步",
}


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-5s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # akshare 内部用的 tqdm/urllib3 日志太吵
    for noisy in ("urllib3", "apscheduler.executors.default"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _print_sync_table(store: Store, limit: int | None = None) -> None:
    frame = store.sync_table()
    if frame.empty:
        print("同步表为空，先执行：python -m data universe")
        return

    frame = frame.copy()
    frame["是否退市"] = frame["is_delisted"].map({1: "是", 0: "否"})
    frame["已完成"] = frame["is_completed"].map({1: "是", 0: "否"})
    view = frame[[c for c in SYNC_COLUMNS if c in frame.columns]].rename(columns=SYNC_COLUMNS)
    if limit:
        view = view.head(limit)

    with pd.option_context("display.width", 200, "display.max_columns", 30,
                           "display.unicode.east_asian_width", True):
        print(view.to_string(index=False))

    counts = store.counts()
    print(f"\n合计 {counts['symbols']} 只 | 已完成 {counts['completed']} | "
          f"未完成 {counts['pending']} | 无数据 {counts['no_data']} | "
          f"异常 {counts['errors']} | 日线 {counts['bars']:,} 行")


def cmd_init(config: SyncConfig, args: argparse.Namespace) -> int:
    config.ensure_dirs()
    config.save()
    Store.from_config(config)
    print(f"数据目录 {config.root}")
    print(f"数据库   {config.db_path}")
    print(f"限速     {config.interval} 秒/次 | 单次深度 {config.chunk_days or '不限'} 交易日")
    print(f"Cron     {config.cron}（{config.timezone}）")
    return 0


def cmd_calendar(config: SyncConfig, args: argparse.Namespace) -> int:
    syncer = build_syncer(config)
    count = syncer.ensure_calendar()
    start, end, total = syncer.store.calendar_range()
    print(f"交易日历已写入 {count} 条，当前库内 {total} 个交易日（{start} ~ {end}）")
    return 0


def cmd_universe(config: SyncConfig, args: argparse.Namespace) -> int:
    if args.stocks:
        config.seed_stocks = True
    syncer = build_syncer(config)
    symbols = args.symbol or config.seed_indices
    count = syncer.seed_universe(symbols=symbols, include_stocks=config.seed_stocks)
    print(f"同步表已写入 {count} 条（含股票：{'是' if config.seed_stocks else '否'}）")
    _print_sync_table(syncer.store, limit=None if args.all else 20)
    return 0


def cmd_sync(config: SyncConfig, args: argparse.Namespace) -> int:
    state_dir = config.state_dir

    # 本次只数上限：Web 控制台选的「全部」会传 --limit 0，
    # 队列长度本身就是真实条数，所以把上限顶到一个远大于全市场的值即可。
    limit = getattr(args, "limit", None)
    if limit is not None:
        config.max_symbols_per_run = limit if limit > 0 else UNLIMITED_PER_RUN

    # 定时任务与手动执行共用一把锁：两个进程同时写同一 (symbol, year) 分片会互相覆盖
    lock = RunLock(lock_file(state_dir))
    if not lock.acquire():
        print("另一个同步进程正在运行（定时任务或另一个 sync），本次退出。")
        return 3

    trigger = getattr(args, "trigger", "manual")
    flag = stop_flag(state_dir)
    flag.unlink(missing_ok=True)      # 清掉上一轮「停止」留下的请求

    # Web 控制台拉起时会注入日志路径；命令行手敲则没有，此时把旧路径清掉避免误导
    log_hint = os.environ.get("FIN_MANUAL_LOG")
    write_manual(
        state_dir, pid=os.getpid(), status="running", trigger=trigger,
        started_at=now_iso(), finished_at=None, done=0,
        total=estimate_total(config), symbols=0, bars_written=0,
        requests=0, error=None, log_path=log_hint,
    )

    syncer = build_syncer(config)
    if getattr(args, "no_health", False):
        syncer.health_check = False
    if args.all:
        symbols = None
    elif args.symbol:
        symbols = args.symbol
    else:
        symbols = None  # 走「未完成优先」的默认队列

    # 进度写盘要节流：一只票 1 秒，每只都刷 JSON 没必要，2 秒一次足够页面显示
    last = [0.0]

    def _progress(done: int, total: int, report: object) -> None:
        moment = time.monotonic()
        if done < total and moment - last[0] < 2.0:
            return
        last[0] = moment
        write_manual(
            state_dir, done=done, total=total,
            symbols=getattr(report, "symbols", done),
            bars_written=getattr(report, "bars_written", 0),
            requests=getattr(report, "requests", 0),
        )

    try:
        report = syncer.run(
            symbols=symbols,
            chunk_days=args.chunk,
            trigger=trigger,
            refresh_calendar=not args.no_calendar,
            on_progress=_progress,
            should_stop=flag.is_file,     # 优雅停止：两只票之间退出，不打断分片写入
        )
    except Exception as exc:  # noqa: BLE001 - 失败也要留下可读状态给页面
        write_manual(state_dir, status="error", finished_at=now_iso(), error=str(exc)[:500])
        raise
    finally:
        lock.release()

    write_manual(
        state_dir, status=report.status, finished_at=now_iso(),
        done=report.symbols, total=report.total or report.symbols,
        symbols=report.symbols, bars_written=report.bars_written,
        requests=report.requests, error=None,
    )
    flag.unlink(missing_ok=True)

    print("\n" + report.summary())
    for note in report.notes:
        print(f"  · {note}")

    _print_sync_table(syncer.store, limit=None if args.all else 20)

    if args.export:
        for row in syncer.store.list_symbols(limit=len(symbols) if symbols else None):
            path = syncer.export_csv(row["symbol"])
            if path:
                print(f"导出 {path}")
    return 0 if report.status in ("ok", "empty") else 2


def cmd_status(config: SyncConfig, args: argparse.Namespace) -> int:
    store = Store.from_config(config)
    _print_sync_table(store, limit=args.limit)
    runs = store.recent_runs(5)
    if not runs.empty:
        print("\n最近运行：")
        print(runs[["id", "started_at", "trigger", "symbols", "bars_written",
                    "requests", "status"]].to_string(index=False))
    return 0


def cmd_verify(config: SyncConfig, args: argparse.Namespace) -> int:
    store = Store.from_config(config)
    syncer = build_syncer(config)
    targets = args.symbol or [r["symbol"] for r in store.list_symbols()]
    bad = 0
    for symbol in targets:
        result = syncer.verify(symbol)
        flag = "OK " if result["ok"] else "BAD"
        print(f"[{flag}] {symbol} 行数={result['rows']} 区间={result.get('range')} "
              f"隐含均价={result.get('implied_price')}")
        for issue in result["issues"]:
            print(f"        - {issue}")
        bad += 0 if result["ok"] else 1
    print(f"\n校验完成：{len(targets)} 只，异常 {bad} 只")
    return 0 if bad == 0 else 1


def cmd_health(config: SyncConfig, args: argparse.Namespace) -> int:
    """数据体检。退出码：0 = 达标（或只有提示），1 = 有异常项。"""
    from data import health

    store = Store.from_config(config)
    report = health.run_health(
        store,
        config,
        sample=args.sample,
        sample_offset=args.offset,
        only=args.check,
    )
    path = health.save_report(report, config.state_dir / "health.json")

    if args.json:
        import json

        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=1))
    else:
        print(f"数据体检  {report.generated_at}    期望交易日 {report.expected_day or '—'}")
        print(health.render(report))
        print(f"明细已写入 {path}")

    if report.grade == health.FAIL:
        return 1
    if report.grade == health.WARN and args.strict:
        return 1
    return 0


def cmd_once(config: SyncConfig, args: argparse.Namespace) -> int:
    return cmd_sync(config, argparse.Namespace(
        symbol=args.symbol, chunk=args.chunk, all=False,
        trigger="cron", no_calendar=False, export=False,
        no_health=getattr(args, "no_health", False),
    ))


def cmd_serve(config: SyncConfig, args: argparse.Namespace) -> int:
    serve(config)
    return 0


def cmd_migrate(config: SyncConfig, args: argparse.Namespace) -> int:
    """把 SQLite 存量日线迁到 Parquet 分片（S3）。"""
    from data.store.migrate import migrate

    print(f"源库  {config.db_path}")
    print(f"目标  {config.parquet_dir}")
    report = migrate(
        str(config.db_path),
        str(config.parquet_dir),
        verify=not args.no_verify,
        drop=args.drop,
    )
    print(f"\n迁移 {report['symbols']} 只 / {report['rows']:,} 行")
    if report["issues"]:
        print(f"校验发现 {len(report['issues'])} 个问题，已保留旧表：")
        for issue in report["issues"][:20]:
            print(f"  - {issue}")
        return 1
    if not args.no_verify:
        print("校验通过：行数、起止日期、最近 3 日 OHLCV 全部一致")
    if report["dropped"]:
        print("已删除 SQLite 中的 daily_bar 表")
    return 0


def cmd_migrate_sqlite(config: SyncConfig, args: argparse.Namespace) -> int:
    """把 Parquet 分片全量灌回 SQLite 单表（S2）。"""
    from data.store.migrate import migrate_to_sqlite

    print(f"源    {config.parquet_dir}")
    print(f"目标  {config.db_path}（只重建 daily_bar，元数据表不动）")
    report = migrate_to_sqlite(
        str(config.db_path),
        str(config.parquet_dir),
        verify=not args.no_verify,
    )
    print(f"\n导入 {report['rows']:,} 行 / 源 {report['expected']:,} 行 / 耗时 {report['seconds']:.0f}s")
    if report["rows"] != report["expected"]:
        print(f"行数不一致，差 {report['expected'] - report['rows']:,}")
        return 1
    if report["issues"]:
        print(f"校验发现 {len(report['issues'])} 个问题：")
        for issue in report["issues"][:20]:
            print(f"  - {issue}")
        return 1
    if not args.no_verify:
        print("校验通过：总行数、抽样标的行数/起止日期、最近 3 日 OHLCV 全部一致")
    return 0


def cmd_backfill_adjust(config: SyncConfig, args: argparse.Namespace) -> int:
    """回填后复权因子（adj_factor / hfq_close）。"""
    from data.factors import fetch_factors, verify_factors, write_factors

    store = Store.from_config(config)
    if store.backend != "sqlite":
        print(f"当前后端是 {store.backend}，因子回填只支持 sqlite（先把 storage 配成 sqlite）")
        return 1

    symbols: list[str] | None = None
    if args.symbol:
        symbols = [s.lower() for s in args.symbol]
    elif args.missing:
        symbols = store.meta.symbols_with_null_factor()
        print(f"因子缺失的标的：{len(symbols)} 只")

    if not args.write_only:
        print(f"① 取因子（新浪主源 + gbbq 兜底），并发 {args.workers}，请求间隔 {args.interval}s")
        report = fetch_factors(
            store,
            symbols,
            workers=args.workers,
            interval=args.interval,
            force=args.force,
            progress=print,
        )
        summary = report.as_dict()
        print(f"   完成 {summary['fetched']} 只（新浪 {summary['sina']} / gbbq {summary['gbbq']}"
              f" / flat {summary['flat']}），跳过 {summary['skipped']}，失败 {summary['failed']}，"
              f"耗时 {summary['seconds']}s")
        for symbol, reason in report.failed[:10]:
            print(f"   ! {symbol}: {reason}")
        if report.aborted:
            print(f"   已中止：{report.aborted}")
            return 2

    if not args.fetch_only:
        print("② 回写日线表（只改 adj_factor / hfq_close，不碰索引）")
        written = write_factors(store, symbols, progress=print)
        stats = written.as_dict()
        print(f"   完成 {stats['symbols']} 只 / {stats['rows']:,} 行，"
              f"其中因子恒为 1 的标的 {stats['flat_symbols']} 只，耗时 {stats['seconds']}s")

    state = store.meta.adj_summary()
    print(f"③ 现状：{state['symbols']} 只已取因子 {state['by_source']}，"
          f"待回写 {state['pending_write']} 只，日线中 adj_factor 仍为空 {state['null_rows']:,} 行")

    if args.verify:
        print(f"④ 抽取 {args.verify} 只用新浪后复权序列反查")
        result = verify_factors(store, sample=args.verify)
        for item in result["worst"]:
            gbbq = "—" if item["vs_gbbq"] is None else f"{item['vs_gbbq']:.1e}"
            print(f"   {item['symbol']:10} 行={item['rows']:5d} "
                  f"对新浪最大误差={item['max_error']:.1e} 中位={item['median_error']:.1e} "
                  f"对 gbbq 偏差={gbbq}")
        if result["sina_missing"]:
            print(f"   （{result['sina_missing']} 只取不到新浪后复权，未参与校验）")
    return 0


def cmd_install_task(config: SyncConfig, args: argparse.Namespace) -> int:
    ok = register_task(config, name=args.name)
    print("计划任务注册成功" if ok else "计划任务注册失败，请查看日志")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m data",
        description="AKShare 本地数据同步（倒序补历史 + Cron 定时）",
    )
    parser.add_argument("--root", help="数据根目录，默认 <项目>/var（db/ parquet/ state/ logs/）")
    parser.add_argument("-v", "--verbose", action="store_true")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="初始化目录与数据库").set_defaults(func=cmd_init)
    sub.add_parser("calendar", help="同步交易日历").set_defaults(func=cmd_calendar)

    p = sub.add_parser("universe", help="写入证券清单（默认上证指数 + A股指数）")
    p.add_argument("--symbol", nargs="*", help="自定义标的，如 sh000001 sz399001")
    p.add_argument("--stocks", action="store_true", help="同时纳入全部 A 股（含退市）")
    p.add_argument("--all", action="store_true", help="打印全部行")
    p.set_defaults(func=cmd_universe)

    p = sub.add_parser("sync", help="执行一次倒序同步")
    p.add_argument("--symbol", nargs="*", help="只同步指定标的")
    p.add_argument("--chunk", type=int, help="本次每只证券向前补多少个交易日（0=补到上市日）")
    p.add_argument(
        "--limit", type=int,
        help="本次最多处理多少只（覆盖配置的 max_symbols_per_run；0=不限，一次补齐全部待同步）",
    )
    p.add_argument("--all", action="store_true", help="打印全部行")
    p.add_argument("--export", action="store_true", help="同步后导出 CSV")
    p.add_argument("--no-calendar", action="store_true", help="跳过交易日历刷新")
    p.add_argument("--no-health", action="store_true", help="跑完不做数据体检")
    p.add_argument("--trigger", default="manual")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("status", help="查看同步表")
    p.add_argument("--limit", type=int)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("verify", help="按数据字典第六节校验落库结果")
    p.add_argument("--symbol", nargs="*")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("health", help="数据体检：完整性 / 准确性 / 一致性 / 新鲜度")
    p.add_argument("--sample", type=int, default=200, help="因子单调性抽样只数（默认 200）")
    p.add_argument("--offset", type=int, default=0, help="抽样偏移，配合 --sample 换一批")
    p.add_argument("--check", nargs="*", help="只跑指定项，如 rows.meta price.jump")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--strict", action="store_true", help="warn 也让退出码为 1")
    p.set_defaults(func=cmd_health)

    p = sub.add_parser("once", help="定时任务实际调用的动作")
    p.add_argument("--symbol", nargs="*")
    p.add_argument("--chunk", type=int)
    p.add_argument("--no-health", action="store_true", help="跑完不做数据体检")
    p.set_defaults(func=cmd_once)

    sub.add_parser("serve", help="常驻运行，按 Cron 表达式触发").set_defaults(func=cmd_serve)

    p = sub.add_parser("migrate-parquet", help="把 SQLite 存量日线迁移为 Parquet 分片")
    p.add_argument("--drop", action="store_true", help="校验通过后删除 SQLite 旧表")
    p.add_argument("--no-verify", action="store_true", help="跳过一致性校验")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("migrate-sqlite", help="把 Parquet 分片全量灌回 SQLite 单表（S2）")
    p.add_argument("--no-verify", action="store_true", help="跳过一致性校验")
    p.set_defaults(func=cmd_migrate_sqlite)

    p = sub.add_parser("backfill-adjust",
                       help="回填后复权因子 adj_factor / hfq_close（新浪主源 + gbbq 兜底）")
    p.add_argument("--symbol", nargs="*", help="只处理指定标的")
    p.add_argument("--workers", type=int, default=3, help="取因子的并发数（默认 3）")
    p.add_argument("--interval", type=float, default=0.25, help="请求最小间隔秒数（默认 0.25）")
    p.add_argument("--force", action="store_true", help="已取过因子的也重新取")
    p.add_argument("--missing", action="store_true", help="只补日线里 adj_factor 为空的标的")
    p.add_argument("--fetch-only", action="store_true", help="只取因子，不回写日线")
    p.add_argument("--write-only", action="store_true", help="只回写日线，不联网取因子")
    p.add_argument("--verify", type=int, default=10, help="抽取多少只用新浪后复权校验（0=不校验）")
    p.set_defaults(func=cmd_backfill_adjust)

    p = sub.add_parser("install-task", help="注册 Windows 计划任务")
    p.add_argument("--name", default="AkShareSync")
    p.set_defaults(func=cmd_install_task)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose)
    config = SyncConfig.load(args.root)
    config.ensure_dirs()
    return args.func(config, args)
