"""Durable lifecycle for user-level goals that span multiple Xi Runs.

A Goal is intentionally distinct from a Session: one Goal can link several
Sessions/Traces, while each Run keeps its existing Runtime semantics.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Iterator, Mapping
from uuid import uuid4

from .events import Event


GOAL_STATUSES = frozenset(
    {"ready", "running", "waiting", "blocked", "completed", "cancelled"}
)
_TERMINAL_STATUSES = frozenset({"completed", "cancelled"})
_GOAL_ID_RE = re.compile(r"^g-[0-9a-f]{16}$")
_SCHEMA_VERSION = 1


class GoalError(ValueError):
    """A Goal is missing, corrupt, or cannot make the requested transition."""


@dataclass(frozen=True, slots=True)
class GoalRun:
    run_id: str
    session_id: str
    trace_path: Path
    started_at: str
    status: str = "running"
    finished_at: str | None = None
    completion_status: str | None = None
    termination_reason: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "trace_path": str(self.trace_path),
            "started_at": self.started_at,
            "status": self.status,
            "finished_at": self.finished_at,
            "completion_status": self.completion_status,
            "termination_reason": self.termination_reason,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class Goal:
    goal_id: str
    workspace: Path
    description: str
    status: str
    created_at: str
    updated_at: str
    runs: tuple[GoalRun, ...] = ()
    completion_source: str | None = None
    completion_note: str | None = None
    cancellation_note: str | None = None
    execution_workspace: Path | None = None
    worktree_branch: str | None = None
    worktree_base_revision: str | None = None
    worktree_cleaned_at: str | None = None

    @property
    def latest_run(self) -> GoalRun | None:
        return self.runs[-1] if self.runs else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "workspace": str(self.workspace),
            "description": self.description,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "runs": [run.to_dict() for run in self.runs],
            "completion_source": self.completion_source,
            "completion_note": self.completion_note,
            "cancellation_note": self.cancellation_note,
            "execution_workspace": (
                str(self.execution_workspace) if self.execution_workspace is not None else None
            ),
            "worktree_branch": self.worktree_branch,
            "worktree_base_revision": self.worktree_base_revision,
            "worktree_cleaned_at": self.worktree_cleaned_at,
        }


class GoalStore:
    """Append-only, workspace-scoped Goal lifecycle ledger.

    The ledger is the source of truth; ``get`` and ``list`` rebuild immutable
    projections from its events. Runtime events are linked by run/session IDs
    and trace path rather than changing the existing Trace schema.
    """

    def __init__(self, workspace: str | Path) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        if not self.workspace.exists() or not self.workspace.is_dir():
            raise GoalError(f"Goal 工作区不是目录: {self.workspace}")
        self.directory = self.workspace / ".xi" / "goals"
        # Resolve before creating directories: ``.xi`` itself could be a
        # symlink/junction outside the workspace, and mkdir must not create
        # Goal state there before we reject it.
        if not _is_within(self.directory.resolve(), self.workspace):
            raise GoalError("Goal 数据目录不能通过符号链接离开工作区")
        self.directory.mkdir(parents=True, exist_ok=True)
        if not _is_within(self.directory.resolve(), self.workspace):
            raise GoalError("Goal 数据目录不能通过符号链接离开工作区")
        self.path = self.directory / "events.jsonl"
        self._ledger_lock = self.directory / ".events.lock"
        self._run_locks = self.directory / "run-locks"

    def create(self, description: str) -> Goal:
        text = _validate_description(description)
        goal_id = f"g-{uuid4().hex[:16]}"
        with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal 记录正被其他进程更新"):
            self._append_locked(
                "goal_created",
                goal_id,
                {
                    "workspace": str(self.workspace),
                    "description": text,
                },
            )
            goals = self._load_locked()
        return goals[goal_id]

    def get(self, goal_id: str) -> Goal:
        _validate_goal_id(goal_id)
        with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal 记录正被其他进程更新"):
            goals = self._load_locked()
        try:
            return goals[goal_id]
        except KeyError:
            raise GoalError(f"找不到 Goal: {goal_id}") from None

    def list(self) -> list[Goal]:
        with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal 记录正被其他进程更新"):
            goals = self._load_locked()
        return sorted(goals.values(), key=lambda goal: (goal.created_at, goal.goal_id))

    def attach_worktree(
        self,
        goal_id: str,
        *,
        execution_workspace: str | Path,
        branch: str,
        base_revision: str,
    ) -> Goal:
        """Persist the one isolated Git workspace that all Goal Runs share."""

        _validate_goal_id(goal_id)
        path = Path(execution_workspace).expanduser().resolve()
        clean_branch = str(branch).strip()
        clean_revision = str(base_revision).strip()
        if clean_branch != f"xi/goal/{goal_id}":
            raise GoalError("Goal worktree branch does not match its Goal ID")
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", clean_revision):
            raise GoalError("Goal worktree base revision must be a full Git commit ID")
        if _is_within(path, self.workspace):
            raise GoalError("Goal execution workspace must be outside its source workspace")
        with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal ledger is being updated"):
            goals = self._load_locked()
            goal = _get_goal(goals, goal_id)
            if goal.execution_workspace is not None:
                if (
                    goal.execution_workspace == path
                    and goal.worktree_branch == clean_branch
                    and goal.worktree_base_revision == clean_revision
                ):
                    return goal
                raise GoalError("Goal already has a different persistent worktree")
            if goal.status != "ready" or goal.runs:
                raise GoalError("A Goal worktree must be attached before its first Run")
            self._append_locked(
                "goal_worktree_attached",
                goal_id,
                {
                    "execution_workspace": str(path),
                    "branch": clean_branch,
                    "base_revision": clean_revision,
                },
            )
            return _get_goal(self._load_locked(), goal_id)

    def mark_worktree_cleaned(
        self,
        goal_id: str,
        *,
        execution_workspace: str | Path,
        branch: str,
        base_revision: str,
    ) -> Goal:
        """Record explicit worktree removal after a completed Goal is cleaned."""

        _validate_goal_id(goal_id)
        path = Path(execution_workspace).expanduser().resolve()
        with self.run_lease(goal_id):
            with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal ledger is being updated"):
                goal = _get_goal(self._load_locked(), goal_id)
                if goal.worktree_cleaned_at is not None:
                    return goal
                if goal.status != "completed":
                    raise GoalError("只有已完成的 Goal 才能记录 worktree 清理")
                if (
                    goal.execution_workspace != path
                    or goal.worktree_branch != branch
                    or goal.worktree_base_revision != base_revision
                ):
                    raise GoalError("Goal worktree metadata changed before cleanup could be recorded")
                self._append_locked(
                    "goal_worktree_cleaned",
                    goal_id,
                    {
                        "execution_workspace": str(path),
                        "branch": branch,
                        "base_revision": base_revision,
                    },
                )
                return _get_goal(self._load_locked(), goal_id)

    def complete(self, goal_id: str, *, note: str = "用户确认完成") -> Goal:
        return self._change_terminal(goal_id, "goal_completed", note=note)

    def cancel(self, goal_id: str, *, note: str = "用户取消") -> Goal:
        return self._change_terminal(goal_id, "goal_cancelled", note=note)

    @contextmanager
    def run_lease(self, goal_id: str) -> Iterator[None]:
        """Prevent concurrent CLI processes from running the same Goal.

        The OS releases the lock if Xi crashes, so a subsequent invocation can
        reconcile an orphaned ``running`` state instead of getting stuck.
        """

        self.get(goal_id)
        lock_path = self._run_locks / f"{goal_id}.lock"
        with _file_lock(
            lock_path,
            timeout_seconds=0.0,
            busy_message=f"Goal {goal_id} 正在运行；不能并发启动第二个 Run",
        ):
            yield

    def reconcile_interrupted(self, goal_id: str) -> Goal:
        """Reconcile a previous Run after its execution lease is acquired.

        If a terminal Runtime event reached the Trace but not this ledger, it is
        imported. Otherwise the orphan is recorded as interrupted and becomes
        resumable. The caller must hold ``run_lease`` for this Goal.
        """

        _validate_goal_id(goal_id)
        with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal 记录正被其他进程更新"):
            goals = self._load_locked()
            goal = _get_goal(goals, goal_id)
            if goal.status != "running":
                return goal
            attempt = goal.latest_run
            if attempt is None:
                raise GoalError("Goal 状态损坏：running 但没有关联 Run")
            terminal = _trace_terminal_event(attempt.trace_path, attempt.run_id)
            if terminal is not None:
                self._observe_runtime_event_locked(goals, goal_id, attempt.trace_path, terminal)
            else:
                self._append_locked(
                    "goal_run_failed",
                    goal_id,
                    {
                        "run_id": attempt.run_id,
                        "trace_path": str(attempt.trace_path),
                        "termination_reason": "interrupted",
                        "error": "运行进程退出，Trace 中没有 Run 终止事件",
                    },
                )
            return _get_goal(self._load_locked(), goal_id)

    def observe_runtime_event(
        self,
        goal_id: str,
        trace_path: str | Path,
        event: Event,
    ) -> Goal:
        """Project a persisted Runtime event into the Goal lifecycle."""

        if event.type not in {"run_started", "run_finished", "run_failed"}:
            return self.get(goal_id)
        trace = Path(trace_path).expanduser().resolve()
        with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal 记录正被其他进程更新"):
            goals = self._load_locked()
            self._observe_runtime_event_locked(goals, goal_id, trace, event)
            return _get_goal(self._load_locked(), goal_id)

    def _observe_runtime_event_locked(
        self,
        goals: Mapping[str, Goal],
        goal_id: str,
        trace_path: Path,
        event: Event,
    ) -> None:
        goal = _get_goal(goals, goal_id)
        if event.type == "run_started":
            existing = next((run for run in goal.runs if run.run_id == event.run_id), None)
            if existing is not None:
                if existing.trace_path == trace_path and existing.status == "running":
                    return
                raise GoalError(f"Run 已关联到 Goal，拒绝重复启动: {event.run_id}")
            if goal.status not in {"ready", "waiting", "blocked"}:
                raise GoalError(f"Goal 当前状态 {goal.status} 不允许启动 Run")
            self._append_locked(
                "goal_run_started",
                goal_id,
                {
                    "run_id": event.run_id,
                    "session_id": event.session_id or event.run_id,
                    "trace_path": str(trace_path),
                    "source_event_id": event.event_id,
                    "runtime_timestamp": event.timestamp,
                },
            )
            return

        attempt = goal.latest_run
        if (
            goal.status != "running"
            or attempt is None
            or attempt.run_id != event.run_id
            or attempt.trace_path != trace_path
        ):
            raise GoalError(f"Goal 尚未运行此 Run，不能接受 {event.type}: {event.run_id}")
        if event.type == "run_finished":
            raw_completion = event.payload.get("completion_status")
            completion_status = raw_completion if isinstance(raw_completion, str) else "unverified_complete"
            raw_reason = event.payload.get("termination_reason")
            reason = raw_reason if isinstance(raw_reason, str) else "completed"
            self._append_locked(
                "goal_run_finished",
                goal_id,
                {
                    "run_id": event.run_id,
                    "trace_path": str(trace_path),
                    "source_event_id": event.event_id,
                    "completion_status": completion_status,
                    "termination_reason": reason,
                    "runtime_timestamp": event.timestamp,
                },
            )
            return

        raw_reason = event.payload.get("termination_reason")
        reason = raw_reason if isinstance(raw_reason, str) else "run_failed"
        raw_error = event.payload.get("error")
        error = raw_error if isinstance(raw_error, str) else "Run failed"
        self._append_locked(
            "goal_run_failed",
            goal_id,
            {
                "run_id": event.run_id,
                "trace_path": str(trace_path),
                "source_event_id": event.event_id,
                "termination_reason": reason,
                "error": error,
                "runtime_timestamp": event.timestamp,
            },
        )

    def _change_terminal(self, goal_id: str, event_type: str, *, note: str) -> Goal:
        _validate_goal_id(goal_id)
        clean_note = str(note).strip()[:2_000] or ("用户确认完成" if event_type == "goal_completed" else "用户取消")
        # Serialize terminal user actions with Run startup. Checking only the
        # ledger status races with a process that has acquired the Run lease
        # but has not yet persisted its first ``run_started`` event.
        with self.run_lease(goal_id):
            with _file_lock(self._ledger_lock, timeout_seconds=5.0, busy_message="Goal 记录正被其他进程更新"):
                goals = self._load_locked()
                goal = _get_goal(goals, goal_id)
                if goal.status in _TERMINAL_STATUSES:
                    raise GoalError(f"Goal 已处于终态 {goal.status}，不能再次变更")
                if goal.status == "running":
                    raise GoalError("Goal 正在运行；请先中断当前 Run，再操作 Goal")
                self._append_locked(
                    event_type,
                    goal_id,
                    {"note": clean_note, "source": "user"},
                )
                return _get_goal(self._load_locked(), goal_id)

    def _append_locked(self, event_type: str, goal_id: str, payload: Mapping[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        record = {
            "schema_version": _SCHEMA_VERSION,
            "event_id": uuid4().hex,
            "type": event_type,
            "goal_id": goal_id,
            "at": _now(),
            "payload": dict(payload),
        }
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _load_locked(self) -> dict[str, Goal]:
        if not self.path.exists():
            return {}
        records: list[dict[str, Any]] = []
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, 1):
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise GoalError(f"Goal ledger 第 {line_number} 行不是合法 JSON: {exc}") from exc
                    if not isinstance(record, dict):
                        raise GoalError(f"Goal ledger 第 {line_number} 行不是对象")
                    records.append(record)
        except OSError as exc:
            raise GoalError(f"读取 Goal ledger 失败: {exc}") from exc
        return _project_records(records, self.workspace)


@contextmanager
def _file_lock(path: Path, *, timeout_seconds: float, busy_message: str) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = path.open("a+b")
    except OSError as exc:
        raise GoalError(f"无法打开 Goal 锁: {exc}") from exc
    acquired = False
    deadline = time.monotonic() + timeout_seconds
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        while not acquired:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise GoalError(busy_message) from None
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        yield
    finally:
        if acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _project_records(records: list[dict[str, Any]], workspace: Path) -> dict[str, Goal]:
    goals: dict[str, Goal] = {}
    for index, record in enumerate(records, 1):
        version = record.get("schema_version")
        event_type = record.get("type")
        goal_id = record.get("goal_id")
        at = record.get("at")
        payload = record.get("payload")
        if version != _SCHEMA_VERSION or not isinstance(event_type, str) or not isinstance(goal_id, str) or not isinstance(at, str) or not isinstance(payload, dict):
            raise GoalError(f"Goal ledger 第 {index} 条事件结构无效")
        try:
            _validate_goal_id(goal_id)
        except GoalError as exc:
            raise GoalError(f"Goal ledger 第 {index} 条事件 ID 无效: {exc}") from None
        current = goals.get(goal_id)
        if event_type == "goal_created":
            if current is not None:
                raise GoalError(f"Goal ledger 第 {index} 条重复创建 {goal_id}")
            raw_workspace = payload.get("workspace")
            description = payload.get("description")
            if not isinstance(raw_workspace, str) or Path(raw_workspace).expanduser().resolve() != workspace or not isinstance(description, str) or not description.strip():
                raise GoalError(f"Goal ledger 第 {index} 条创建事件无效")
            goals[goal_id] = Goal(
                goal_id=goal_id,
                workspace=workspace,
                description=description,
                status="ready",
                created_at=at,
                updated_at=at,
            )
            continue
        if current is None:
            raise GoalError(f"Goal ledger 第 {index} 条事件引用了未创建的 Goal: {goal_id}")
        goals[goal_id] = _apply_event(current, event_type, at, payload, index)
    return goals


def _apply_event(goal: Goal, event_type: str, at: str, payload: Mapping[str, Any], index: int) -> Goal:
    if goal.status in _TERMINAL_STATUSES and event_type != "goal_worktree_cleaned":
        raise GoalError(f"Goal ledger 第 {index} 条事件在终态后继续修改 {goal.goal_id}")
    runs = list(goal.runs)
    completion_source = goal.completion_source
    completion_note = goal.completion_note
    cancellation_note = goal.cancellation_note
    execution_workspace = goal.execution_workspace
    worktree_branch = goal.worktree_branch
    worktree_base_revision = goal.worktree_base_revision
    worktree_cleaned_at = goal.worktree_cleaned_at
    status = goal.status

    if event_type == "goal_worktree_attached":
        raw_path = payload.get("execution_workspace")
        raw_branch = payload.get("branch")
        raw_revision = payload.get("base_revision")
        if status != "ready" or runs or execution_workspace is not None:
            raise GoalError(f"Goal ledger record {index} cannot attach a worktree now")
        if not all(isinstance(value, str) and value for value in (raw_path, raw_branch, raw_revision)):
            raise GoalError(f"Goal ledger record {index} has invalid worktree metadata")
        path = Path(raw_path).expanduser().resolve()
        if _is_within(path, goal.workspace):
            raise GoalError(f"Goal ledger record {index} worktree is not isolated")
        if raw_branch != f"xi/goal/{goal.goal_id}":
            raise GoalError(f"Goal ledger record {index} branch does not match the Goal ID")
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", raw_revision):
            raise GoalError(f"Goal ledger record {index} has an invalid base revision")
        execution_workspace = path
        worktree_branch = raw_branch
        worktree_base_revision = raw_revision
    elif event_type == "goal_run_started":
        run_id = payload.get("run_id")
        session_id = payload.get("session_id")
        trace_path = payload.get("trace_path")
        runtime_timestamp = payload.get("runtime_timestamp", at)
        if status not in {"ready", "waiting", "blocked"}:
            raise GoalError(f"Goal ledger 第 {index} 条事件不允许从 {status} 启动 Run")
        if not all(isinstance(value, str) and value for value in (run_id, session_id, trace_path, runtime_timestamp)):
            raise GoalError(f"Goal ledger 第 {index} 条 Run 启动事件无效")
        if any(run.run_id == run_id for run in runs):
            raise GoalError(f"Goal ledger 第 {index} 条重复关联 Run: {run_id}")
        runs.append(
            GoalRun(
                run_id=run_id,
                session_id=session_id,
                trace_path=Path(trace_path).expanduser().resolve(),
                started_at=runtime_timestamp,
            )
        )
        status = "running"
    elif event_type in {"goal_run_finished", "goal_run_failed"}:
        run_id = payload.get("run_id")
        if status != "running" or not runs or run_id != runs[-1].run_id or runs[-1].status != "running":
            raise GoalError(f"Goal ledger 第 {index} 条终止事件没有匹配的运行中 Run")
        runtime_timestamp = payload.get("runtime_timestamp", at)
        if not isinstance(runtime_timestamp, str) or not runtime_timestamp:
            raise GoalError(f"Goal ledger 第 {index} 条 Run 终止时间无效")
        prior = runs[-1]
        if event_type == "goal_run_finished":
            completion_status = payload.get("completion_status")
            reason = payload.get("termination_reason")
            if not isinstance(completion_status, str) or not isinstance(reason, str):
                raise GoalError(f"Goal ledger 第 {index} 条 Run 完成事件无效")
            runs[-1] = GoalRun(
                **{
                    **prior.to_dict(),
                    "trace_path": prior.trace_path,
                    "status": "finished",
                    "finished_at": runtime_timestamp,
                    "completion_status": completion_status,
                    "termination_reason": reason,
                }
            )
            if completion_status == "verified_complete":
                status = "completed"
                completion_source = "verification"
                completion_note = "Runtime Completion Contract: verified_complete"
            elif completion_status == "blocked":
                status = "blocked"
            else:
                status = "waiting"
        else:
            reason = payload.get("termination_reason")
            error = payload.get("error")
            if not isinstance(reason, str) or not isinstance(error, str):
                raise GoalError(f"Goal ledger 第 {index} 条 Run 失败事件无效")
            runs[-1] = GoalRun(
                **{
                    **prior.to_dict(),
                    "trace_path": prior.trace_path,
                    "status": "failed",
                    "finished_at": runtime_timestamp,
                    "termination_reason": reason,
                    "error": error,
                }
            )
            status = "blocked"
    elif event_type == "goal_completed":
        if status == "running":
            raise GoalError(f"Goal ledger 第 {index} 条事件不能在运行中完成人工确认")
        note = payload.get("note")
        if not isinstance(note, str):
            raise GoalError(f"Goal ledger 第 {index} 条人工完成事件无效")
        status = "completed"
        completion_source = "user"
        completion_note = note
    elif event_type == "goal_cancelled":
        if status == "running":
            raise GoalError(f"Goal ledger 第 {index} 条事件不能在运行中取消")
        note = payload.get("note")
        if not isinstance(note, str):
            raise GoalError(f"Goal ledger 第 {index} 条取消事件无效")
        status = "cancelled"
        cancellation_note = note
    elif event_type == "goal_worktree_cleaned":
        raw_path = payload.get("execution_workspace")
        raw_branch = payload.get("branch")
        raw_revision = payload.get("base_revision")
        if status != "completed" or goal.execution_workspace is None:
            raise GoalError(f"Goal ledger 第 {index} 条 worktree 清理事件状态无效")
        if worktree_cleaned_at is not None:
            raise GoalError(f"Goal ledger 第 {index} 条重复清理 Goal worktree")
        if (
            not isinstance(raw_path, str)
            or Path(raw_path).expanduser().resolve() != goal.execution_workspace
            or raw_branch != goal.worktree_branch
            or raw_revision != goal.worktree_base_revision
        ):
            raise GoalError(f"Goal ledger 第 {index} 条 worktree 清理元数据不匹配")
        worktree_cleaned_at = at
    else:
        raise GoalError(f"Goal ledger 第 {index} 条未知事件类型: {event_type}")

    return Goal(
        goal_id=goal.goal_id,
        workspace=goal.workspace,
        description=goal.description,
        status=status,
        created_at=goal.created_at,
        updated_at=at,
        runs=tuple(runs),
        completion_source=completion_source,
        completion_note=completion_note,
        cancellation_note=cancellation_note,
        execution_workspace=execution_workspace,
        worktree_branch=worktree_branch,
        worktree_base_revision=worktree_base_revision,
        worktree_cleaned_at=worktree_cleaned_at,
    )


def _get_goal(goals: Mapping[str, Goal], goal_id: str) -> Goal:
    try:
        return goals[goal_id]
    except KeyError:
        raise GoalError(f"找不到 Goal: {goal_id}") from None


def _trace_terminal_event(trace_path: Path, run_id: str) -> Event | None:
    if not trace_path.is_file():
        return None
    last_terminal: Event | None = None
    try:
        with trace_path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                    if not isinstance(raw, dict):
                        raise ValueError("事件不是 JSON object")
                    event = Event.from_dict(raw)
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    raise GoalError(f"Trace 第 {line_number} 行无效，不能恢复 Goal: {exc}") from exc
                if event.run_id == run_id and event.type in {"run_finished", "run_failed"}:
                    last_terminal = event
    except OSError as exc:
        raise GoalError(f"读取 Goal Trace 失败: {exc}") from exc
    return last_terminal


def _validate_description(value: str) -> str:
    if not isinstance(value, str):
        raise GoalError("Goal 描述必须是文本")
    text = value.strip()
    if not text:
        raise GoalError("Goal 描述不能为空")
    if len(text) > 8_000:
        raise GoalError("Goal 描述不能超过 8000 个字符")
    return text


def _validate_goal_id(value: str) -> None:
    if not isinstance(value, str) or not _GOAL_ID_RE.fullmatch(value):
        raise GoalError("Goal ID 格式无效，应为 g- 加 16 位小写十六进制")


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


__all__ = ["Goal", "GoalError", "GoalRun", "GoalStore", "GOAL_STATUSES"]
