"""Platform-aware process-tree termination helpers.

On Windows a command such as ``py -m pip install -e .`` spawns a tree
(``cmd`` -> ``pip`` -> ``python``). Killing only the direct child leaves the
grandchildren orphaned and reparented, still holding the working directory
open, so a later ``git worktree remove`` fails with "Permission denied".

These helpers make the child the root of a new process group / session and
provide a way to terminate the *whole tree*, so the working directory is
actually released. Non-Windows platforms get the same behaviour via process
groups + ``SIGKILL``.

The helpers are pure stdlib (``os`` / ``signal`` / ``subprocess`` / ``sys``)
and import nothing else, so they can be reused from both ``src/xi`` and the
``benchmarks`` harness.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import Any


__all__ = [
    "child_process_group_kwargs",
    "terminate_process_tree",
    "run_with_tree_cleanup",
]


def child_process_group_kwargs() -> dict[str, Any]:
    """Popen kwargs that make the child the root of a new group/session.

    Windows: a new process group (``CREATE_NEW_PROCESS_GROUP``) so
    ``taskkill /T`` can reach the whole tree. POSIX: a new session
    (``start_new_session``) so ``killpg`` can reach the whole tree.
    """
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def terminate_process_tree(proc: subprocess.Popen) -> None:
    """Terminate the entire process tree rooted at ``proc``.

    Windows force-kills the tree with ``taskkill /PID <pid> /T /F``; POSIX kills
    the whole session with ``SIGKILL``. This never raises: a process that has
    already exited is a no-op, and a best-effort kill that cannot be delivered
    is swallowed so the caller can still reap the root. The root is also
    explicitly killed + waited, so it is always reaped even if the tree-kill
    primitive was unavailable (for example inside a restricted sandbox).
    """
    if proc is None:
        return
    if proc.poll() is not None:
        return  # already exited; nothing left to kill
    pid = proc.pid
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            pgid = os.getpgid(pid)
        except (OSError, ProcessLookupError):
            pgid = None
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
    # Belt and braces: make sure the root is dead and reaped.
    try:
        proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def run_with_tree_cleanup(
    cmd,
    *,
    timeout: float | None = None,
    **popen_kwargs: Any,
) -> tuple[subprocess.CompletedProcess, bool]:
    """Run ``cmd`` capturing output, guaranteeing the whole tree dies on timeout.

    In spirit equivalent to ``subprocess.run(cmd, capture_output=True,
    check=False, timeout=timeout, **popen_kwargs)``, but:

    * the child is spawned as a new process-group / session root (see
      :func:`child_process_group_kwargs`), so its grandchildren are reachable;
    * on timeout the *entire tree* is terminated before returning, so no
      orphan keeps the working directory open.

    Returns ``(completed, timed_out)``. ``completed`` is a real
    ``subprocess.CompletedProcess``; its ``stdout`` / ``stderr`` hold whatever
    partial output was captured before the kill. On timeout ``timed_out=True``
    is the authoritative signal and ``returncode`` holds the platform
    force-kill code (e.g. ``1`` on Windows, a negative signal on POSIX);
    callers should map ``timed_out`` to their own convention (for example exit
    code 124) rather than reading ``returncode`` on the timed-out path.
    """
    for key, value in child_process_group_kwargs().items():
        popen_kwargs.setdefault(key, value)
    # 默认等价 capture_output=True（调用方可显式覆盖）：communicate 需要
    # PIPE 才能返回 stdout/stderr。stdin 交给调用方按各自原有语义显式传入
    # （adapter/Docker 用 DEVNULL，executor/run.py 继承父进程），不在此强设。
    popen_kwargs.setdefault("stdout", subprocess.PIPE)
    popen_kwargs.setdefault("stderr", subprocess.PIPE)
    proc = subprocess.Popen(cmd, **popen_kwargs)
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_process_tree(proc)
        # Drain the pipes after the kill so partial output is preserved. The
        # root is already reaped by terminate_process_tree, so this returns
        # promptly; the nested guards are a safety net for a stuck tree.
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except (OSError, ProcessLookupError):
                pass
            stdout, stderr = proc.communicate()
    return (
        subprocess.CompletedProcess(
            args=cmd, returncode=proc.returncode, stdout=stdout, stderr=stderr
        ),
        timed_out,
    )
