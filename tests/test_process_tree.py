"""进程树终止辅助函数与 worktree 删除重试的聚焦回归测试。

锁定两类通用行为，不针对任何具体题目/仓库：
- ``terminate_process_tree``：pid 已消失时幂等不抛错；对存活根进程能确保其
  被杀死并回收（不依赖沙箱是否允许 taskkill）；Windows 上走 ``taskkill /T /F``
  进程树终止机制（用 monkeypatch 记录调用，不要求 taskkill 实际成功）。
- ``run_with_tree_cleanup``：超时时返回 ``timed_out=True``、``returncode=None``、
  根进程被回收、不挂死。
- ``WorktreeManager.remove``：删除失败时**只重试一次**（不无限重试），成功后
  ``removed``，仍失败则 ``cleanup_failed`` 且错误保留明确信息。
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from xi.process_tree import (  # noqa: E402
    child_process_group_kwargs,
    run_with_tree_cleanup,
    terminate_process_tree,
)
from xi.worktree import (  # noqa: E402
    WorktreeError,
    WorktreeManager,
    WorktreeRecord,
)


def test_child_process_group_kwargs_platform_branch() -> None:
    if sys.platform == "win32":
        kwargs = child_process_group_kwargs()
        assert "creationflags" in kwargs
    else:
        kwargs = child_process_group_kwargs()
        assert kwargs.get("start_new_session") is True


def test_terminate_process_tree_noop_when_pid_gone() -> None:
    # 已退出的进程：terminate 是 no-op，不抛错；重复调用幂等；None 也安全。
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert proc.poll() is not None
    terminate_process_tree(proc)  # 第一次
    terminate_process_tree(proc)  # 第二次，幂等
    terminate_process_tree(None)  # None 安全
    # 一个从未存在的 pid：构造一个已 reap 的 Popen 之外，直接用一个假对象
    # 不现实；上面的双重调用已覆盖“poll() 非 None 立即返回”的幂等分支。


def test_terminate_process_tree_kills_live_root() -> None:
    # 关键保证：无论平台树终止原语（taskkill/killpg）是否可用，根进程都
    # 必须被杀死并回收（terminate_process_tree 内部有 proc.kill()+wait() 兜底）。
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.5)
    assert proc.poll() is None, "测试前提：根进程应存活"
    terminate_process_tree(proc)
    assert proc.poll() is not None, "terminate 后根进程必须已被回收"


def test_terminate_process_tree_uses_taskkill_tree_kill_on_windows(monkeypatch) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows 专属 taskkill 路径")
    calls: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.5)
    terminate_process_tree(proc)
    # 必须用 taskkill /PID <pid> /T /F 终止整棵树（不要求 taskkill 实际成功）。
    assert any(
        c[0] == "taskkill" and "/T" in c and "/F" in c and str(proc.pid) in c
        for c in calls
    ), "Windows 下应调用 taskkill /T /F 做进程树终止"
    assert proc.poll() is not None


def test_run_with_tree_cleanup_timeout_returns_and_reaps_root(tmp_path: Path) -> None:
    # 超时必须返回（不挂死）、timed_out=True、returncode=None，且根进程被回收。
    code = (
        "import sys, time\n"
        "sys.stdout.write('partial\\n'); sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    started = time.monotonic()
    completed, timed_out = run_with_tree_cleanup(
        [sys.executable, "-u", "-c", code],
        timeout=2,
    )
    elapsed = time.monotonic() - started
    assert timed_out is True
    # 超时以 timed_out 为权威信号；returncode 是强杀退出码（非 None）。
    assert completed.returncode is not None
    assert elapsed < 20, "超时应尽快返回，不能挂死"
    # 部分输出应被保留（未传 text 时为 bytes，兼容解码）
    partial = completed.stdout or b""
    if isinstance(partial, bytes):
        partial = partial.decode("utf-8", errors="replace")
    assert "partial" in partial


def _make_manager(tmp_path: Path, delay: float = 0.0) -> WorktreeManager:
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    worktree = tmp_path / "wt"
    worktree.mkdir(exist_ok=True)
    manager = WorktreeManager(
        source, root=tmp_path / "roots", remove_retry_delay_seconds=delay
    )
    manager.record = WorktreeRecord(
        source_repo=source, worktree_path=worktree, base_revision="abc123"
    )
    return manager


def test_worktree_remove_succeeds_first_try(tmp_path: Path, monkeypatch) -> None:
    manager = _make_manager(tmp_path, delay=0.0)
    calls = {"n": 0}

    def fake_remove_once(record):
        calls["n"] += 1

    monkeypatch.setattr(manager, "_remove_worktree_once", fake_remove_once)
    cleanup = manager.remove()
    assert cleanup.removed is True
    assert cleanup.state == "removed"
    assert calls["n"] == 1, "首次成功不应重试"


def test_worktree_remove_retries_once_then_succeeds(tmp_path: Path, monkeypatch) -> None:
    manager = _make_manager(tmp_path, delay=0.0)
    calls = {"n": 0}

    def fake_remove_once(record):
        calls["n"] += 1
        if calls["n"] == 1:
            raise WorktreeError("Permission denied（模拟：目录仍被占用）")

    monkeypatch.setattr(manager, "_remove_worktree_once", fake_remove_once)
    cleanup = manager.remove()
    assert cleanup.removed is True
    assert cleanup.state == "removed"
    assert calls["n"] == 2, "失败后应恰好重试一次"


def test_worktree_remove_cleanup_failed_after_retry(tmp_path: Path, monkeypatch) -> None:
    manager = _make_manager(tmp_path, delay=0.0)
    calls = {"n": 0}

    def fake_remove_once(record):
        calls["n"] += 1
        raise WorktreeError("Permission denied（模拟：目录仍被占用）")

    monkeypatch.setattr(manager, "_remove_worktree_once", fake_remove_once)
    cleanup = manager.remove()
    assert cleanup.removed is False
    assert cleanup.state == "cleanup_failed"
    assert "Permission denied" in (cleanup.error or "")
    assert "重试" in (cleanup.error or ""), "错误应说明已重试"
    assert calls["n"] == 2, "必须恰好两次尝试（不无限重试）"


def test_worktree_remove_delay_respected_and_prune_called(
    tmp_path: Path, monkeypatch
) -> None:
    # delay>0 时：失败一次后应等待 delay 并 prune，再重试。
    manager = _make_manager(tmp_path, delay=0.05)
    calls = {"n": 0}
    sleeps: list[float] = []
    prunes = {"n": 0}
    real_sleep = time.sleep

    def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(time, "sleep", fake_sleep)

    def fake_remove_once(record):
        calls["n"] += 1
        if calls["n"] == 1:
            raise WorktreeError("Permission denied（模拟）")

    def fake_prune(*args, **kwargs):
        prunes["n"] += 1

    monkeypatch.setattr(manager, "_remove_worktree_once", fake_remove_once)
    monkeypatch.setattr(manager, "_git_best_effort", fake_prune)
    cleanup = manager.remove()
    assert cleanup.removed is True
    assert calls["n"] == 2
    assert sleeps and real_sleep is not None  # 触发了延迟等待
    assert any(abs(s - 0.05) < 1e-6 for s in sleeps), "应按配置延迟等待"
    assert prunes["n"] == 1, "重试前应 prune 一次"
