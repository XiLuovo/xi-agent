"""Atomic model-call admission and cooperative cancellation for a task tree."""

from __future__ import annotations

from contextlib import contextmanager
import math
import time
from threading import Event, RLock
from typing import Iterator


class BudgetExceeded(RuntimeError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class TaskCancellation:
    """Cancel one child without cancelling its siblings or the root Run."""

    def __init__(self) -> None:
        self._event = Event()
        self._lock = RLock()
        self.reason = "cancelled_by_parent"

    def cancel(self, reason: str = "cancelled_by_parent") -> None:
        with self._lock:
            if not self._event.is_set():
                self.reason = reason
                self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check_active(self) -> None:
        if self._event.is_set():
            raise BudgetExceeded(self.reason, "子任务已收到取消请求")


class ModelCallBudget:
    """Count adapter calls, including empty-reply retries, before dispatch.

    A deadline prevents new work; it cannot interrupt an in-flight synchronous
    model request. The model adapter's timeout still bounds that request. SDK
    HTTP retries inside one adapter call are not separately counted here.
    """

    def __init__(self, max_calls: int, duration_seconds: float) -> None:
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1:
            raise ValueError("max_calls 必须是正整数")
        if not math.isfinite(duration_seconds) or duration_seconds <= 0:
            raise ValueError("duration_seconds 必须是有限正数")
        self.max_calls = max_calls
        self._lock = RLock()
        self._calls = 0
        self._deadline = time.monotonic() + duration_seconds
        self._pause_started: float | None = None
        self._pause_depth = 0
        self._cancelled = False
        self._parent_reservations: dict[str, int] = {}

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    @property
    def deadline(self) -> float:
        with self._lock:
            paused = 0.0 if self._pause_started is None else time.monotonic() - self._pause_started
            return self._deadline + paused

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @cancelled.setter
    def cancelled(self, value: bool) -> None:
        with self._lock:
            self._cancelled = bool(value)

    @property
    def parent_reserve(self) -> int:
        with self._lock:
            reserve = max(self._parent_reservations.values(), default=0)
            return max(reserve, 2 if len(self._parent_reservations) > 1 else 0)

    def reserve_parent(self, task_id: str, calls: int) -> None:
        with self._lock:
            self._parent_reservations[task_id] = calls

    def release_parent(self, task_id: str) -> None:
        with self._lock:
            self._parent_reservations.pop(task_id, None)

    def check_active(self) -> None:
        with self._lock:
            if self._cancelled:
                raise BudgetExceeded("interrupted", "任务已中断")
            now = self._pause_started if self._pause_started is not None else time.monotonic()
            if now >= self._deadline:
                raise BudgetExceeded("time_budget_exhausted", "达到父子任务共享的时间上限")

    def check_available(self, *, reserve: int = 0) -> None:
        with self._lock:
            self.check_active()
            effective_reserve = max(reserve, self.parent_reserve) if reserve else 0
            if self._calls >= self.max_calls - effective_reserve:
                raise BudgetExceeded("model_call_budget_exhausted", "达到父子任务共享的模型调用上限")

    def acquire(self, *, reserve: int = 0, cancellation: TaskCancellation | None = None) -> None:
        with self._lock:
            if cancellation is not None:
                cancellation.check_active()
            self.check_available(reserve=reserve)
            self._calls += 1

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Exclude approval waiting while background children remain active."""
        with self._lock:
            if self._pause_depth == 0:
                self._pause_started = time.monotonic()
            self._pause_depth += 1
        try:
            yield
        finally:
            with self._lock:
                self._pause_depth -= 1
                if self._pause_depth == 0:
                    self._deadline += time.monotonic() - self._pause_started
                    self._pause_started = None

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "max_model_calls": self.max_calls,
                "model_calls": self._calls,
                "remaining_model_calls": max(self.max_calls - self._calls, 0),
                "parent_reserve": self.parent_reserve,
                "cancelled": self._cancelled,
            }
