"""Run-scoped task modes and capability state (Capability Gating v1).

Intent routing and side-effect control are separated here from both the
prompt keywords and the ordinary allow/ask/deny Policy:

- ``answer``: no workspace tool definitions are sent; side effects are
  forbidden and hand-crafted tool calls are refused.
- ``plan``: only registered read-only tools are exposed; side-effect tools
  are refused even when the model crafts them by hand. Optional child task
  delegation and management enforce read-only roles in the runtime.
- ``auto`` (default): read-only first. In interactive mode the full tool set
  is visible so the model can express a side-effect need, but the first
  ``apply_patch`` / ``run_command`` call stops at the runtime Capability Gate
  and waits for user confirmation. In headless mode only read-only tools are
  sent and the gate always denies.
- ``implement``: explicit implementation mode. Side effects are pre-authorized
  for the current Run (``authorization_source=explicit_mode``) but every call
  still passes the ordinary Policy checks (dangerous commands, workspace
  boundaries, command allowlists, patch review).

The mode only describes the *capability* dimension. The executor
(local/docker), the workspace kind (plain directory/worktree) and the
approval surface (interactive/headless/auto-approve) stay independent.

There is deliberately no router model and no keyword matching anywhere here:
routing failure modes are not part of v1, and a misread task degrades to
read-only instead of granting implementation capability.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable


class TaskMode(str, Enum):
    """The per-task capability mode (spec 5.1)."""

    AUTO = "auto"
    ANSWER = "answer"
    PLAN = "plan"
    IMPLEMENT = "implement"


class CapabilityState(str, Enum):
    """Run-level capability state (spec 6.2)."""

    READONLY = "readonly"
    SIDE_EFFECTS_ALLOWED = "side_effects_allowed"


READONLY_TOOLS = frozenset({"read_file", "search_code"})
SIDE_EFFECT_TOOLS = frozenset({"apply_patch", "run_command"})
MEMORY_WRITE_TOOLS = frozenset({"remember"})
WORKSPACE_MUTATION = "workspace_mutation"
MEMORY_WRITE = "memory_write"

AUTHORIZATION_NONE = "none"
AUTHORIZATION_EXPLICIT_MODE = "explicit_mode"
AUTHORIZATION_USER_APPROVAL = "user_approval"
AUTHORIZATION_MEMORY_MODE = "memory_write_mode"


def normalize_mode(mode: str | TaskMode | None) -> TaskMode:
    """Accept a mode from CLI/config/code and normalize it to :class:`TaskMode`."""

    if mode is None:
        return TaskMode.AUTO
    if isinstance(mode, TaskMode):
        return mode
    stripped = str(mode).strip().casefold()
    try:
        return TaskMode(stripped)
    except ValueError:
        raise ValueError(
            f"未知任务模式: {mode!r}；可选 auto / answer / plan / implement"
        ) from None


def tool_filter_for_mode(
    mode: str | TaskMode,
    interactive: bool,
    *,
    additional_readonly_tools: Iterable[str] = (),
) -> frozenset[str] | None:
    """Names of tools the model may *see*; ``None`` means no filtering.

    Exposure and authorization are two different things (spec 4.2): ``auto``
    interactive keeps the full tool set visible so the model can naturally
    say "I need to modify and run tests", while the runtime gate still blocks
    the side effects until the user confirms. Headless ``auto`` only sends the
    read-only subset, and even hand-crafted side-effect calls are denied.
    """

    mode = normalize_mode(mode)
    readonly_tools = READONLY_TOOLS | frozenset(additional_readonly_tools)
    if mode is TaskMode.ANSWER:
        return frozenset()
    if mode is TaskMode.PLAN:
        return readonly_tools
    if mode is TaskMode.AUTO:
        return None if interactive else readonly_tools
    # implement: full set, side effects pre-authorized.
    return None


def capability_deny_feedback(tool_name: str) -> str:
    """Actionable Chinese feedback for a capability-gated tool (spec 6.4)."""

    return (
        f"当前任务尚未获得工作区副作用授权，未执行 {tool_name}。\n"
        "如果用户只是需要解答，请直接返回答案；如果用户要求修改项目，\n"
        "请等待交互确认或使用 --mode implement。"
    )


def answer_tool_feedback(tool_name: str) -> str:
    """Feedback for hand-crafted tool calls under ``answer`` mode."""

    return (
        f"当前任务运行在 answer 模式，不暴露工作区工具，未执行 {tool_name}。\n"
        "请直接返回答案，不要调用工具。"
    )


@dataclass(slots=True)
class RunCapability:
    """Run-scoped capability state owned by :class:`xi.runtime.AgentRuntime`.

    The state belongs to the current Run only. v1 starts every Run from a
    fresh state derived from the mode, so Resume/Fork never silently inherit
    a previous Run's escalation.
    """

    mode: TaskMode
    state: CapabilityState = CapabilityState.READONLY
    side_effects_authorized: bool = False
    authorization_source: str = AUTHORIZATION_NONE
    memory_write_authorized: bool = False
    memory_write_source: str = AUTHORIZATION_NONE

    @classmethod
    def start(cls, mode: str | TaskMode, *, memory_write: bool = False) -> "RunCapability":
        mode = normalize_mode(mode)
        if mode is TaskMode.IMPLEMENT:
            return cls(
                mode=mode,
                state=CapabilityState.SIDE_EFFECTS_ALLOWED,
                side_effects_authorized=True,
                authorization_source=AUTHORIZATION_EXPLICIT_MODE,
                memory_write_authorized=memory_write,
                memory_write_source=(
                    AUTHORIZATION_MEMORY_MODE if memory_write else AUTHORIZATION_NONE
                ),
            )
        return cls(
            mode=mode,
            memory_write_authorized=memory_write,
            memory_write_source=(
                AUTHORIZATION_MEMORY_MODE if memory_write else AUTHORIZATION_NONE
            ),
        )

    def escalate(self, source: str) -> None:
        """Unlock side effects for the remainder of the current Run."""

        self.state = CapabilityState.SIDE_EFFECTS_ALLOWED
        self.side_effects_authorized = True
        self.authorization_source = source

    def snapshot(self) -> dict[str, Any]:
        """Trace-facing projection recorded on ``run_started.payload``."""

        return {
            "mode": self.mode.value,
            "capability_state": self.state.value,
            "side_effects_authorized": self.side_effects_authorized,
            "authorization_source": self.authorization_source,
            **({
                "memory_write_authorized": self.memory_write_authorized,
                "memory_write_source": self.memory_write_source,
            } if self.memory_write_authorized else {}),
        }


__all__ = [
    "AUTHORIZATION_EXPLICIT_MODE",
    "AUTHORIZATION_MEMORY_MODE",
    "AUTHORIZATION_NONE",
    "AUTHORIZATION_USER_APPROVAL",
    "CapabilityState",
    "MEMORY_WRITE",
    "MEMORY_WRITE_TOOLS",
    "READONLY_TOOLS",
    "RunCapability",
    "SIDE_EFFECT_TOOLS",
    "TaskMode",
    "WORKSPACE_MUTATION",
    "answer_tool_feedback",
    "capability_deny_feedback",
    "normalize_mode",
    "tool_filter_for_mode",
]
