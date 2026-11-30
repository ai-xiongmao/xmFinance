"""scripts/launch.py 的决策逻辑（只测纯函数，不启动任何进程）。

合并入口的核心承诺是「重复双击不会起第二个实例」，判据全在 ``build_plan`` 里，
所以这里只钉住那几条分支：已在跑的跳过、端口被外人占了不起、换端口可以并存。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import launch  # noqa: E402


def plan(**overrides):
    kwargs = dict(
        want_api=True,
        want_sync=True,
        api_pids=[],
        sync_pids=[],
        listeners=set(),
        port=8000,
        config_port=8000,
        heartbeat=None,
    )
    kwargs.update(overrides)
    return launch.build_plan(**kwargs)


def test_fresh_start_launches_both() -> None:
    targets, skip = plan()
    assert targets == ["api", "sync"]
    assert skip == []


def test_running_api_is_skipped() -> None:
    targets, skip = plan(api_pids=[19380])
    assert targets == ["sync"]
    assert any("已在运行" in line for line in skip)


def test_running_sync_is_skipped() -> None:
    targets, skip = plan(sync_pids=[3320], heartbeat="2026-11-29 20:50:00")
    assert targets == ["api"]
    assert any("心跳 2026-11-29 20:50:00" in line for line in skip)


def test_port_taken_by_foreign_process_blocks_api() -> None:
    """端口在监听但没有本项目的 run.py：别硬起，起了也会撞端口。"""
    targets, skip = plan(api_pids=[], listeners={4242})
    assert "api" not in targets
    assert any("已被占用" in line for line in skip)


def test_custom_port_starts_second_instance() -> None:
    """--port 换了端口，8000 上跑着的 run.py 不算「已在本端口运行」。"""
    targets, _ = plan(api_pids=[19380], port=9000, want_sync=False)
    assert targets == ["api"]


def test_only_requested_target() -> None:
    assert plan(want_sync=False)[0] == ["api"]
    assert plan(want_api=False)[0] == ["sync"]
    assert plan(want_api=False, sync_pids=[1])[0] == []


def test_parse_defaults_and_args() -> None:
    args = launch.parse([])
    assert args.target == "all"
    assert args.port is None
    assert args.dry_run is False
    assert args.child is None

    args = launch.parse(["sync", "--port", "9000", "--dry-run"])
    assert args.target == "sync"
    assert args.port == 9000
    assert args.dry_run is True


def test_child_argv_targets() -> None:
    """窗口里真正跑的命令：API 是 run.py，采集是 -m data serve。"""
    api = launch.child_argv("api", 9000)
    assert api[1:] == ["run.py", "--port", "9000"]
    assert "python" in Path(api[0]).name.lower()

    assert launch.child_argv("api")[1:] == ["run.py"]
    assert launch.child_argv("sync")[1:] == ["-m", "data", "serve"]


def test_child_mode_is_internal_arg() -> None:
    """--child 是 spawn 自己用的，不能出现在 --help 里误导用户。"""
    args = launch.parse(["--child", "sync"])
    assert args.child == "sync"
    assert launch.parse([]).child is None
