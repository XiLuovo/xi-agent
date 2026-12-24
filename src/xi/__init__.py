"""Xi — A Python Coding Agent.

Xi is an AI pair programmer that runs in your terminal.
It can read, write, and reason about code using LLMs.
"""

__version__ = "0.1.0"

from .completion import (
    CompletionContract,
    CompletionDecision,
    CompletionEvidence,
    EvidenceCompletionContract,
    PermissiveCompletionContract,
    ToolExecutionEvidence,
)
from .compaction import (
    CompactionError,
    CompactionResult,
    ContextCompactor,
    DeterministicCompactor,
    message_characters,
)
from .context import (
    ContextBuilder,
    Experience,
    RepoGraphContextBuilder,
    RepoMapContextBuilder,
    SearchContextBuilder,
)
from .events import Event, JsonlSessionStore, MemorySessionStore
from .executor import DockerExecutor, DryRunExecutor, ExecutionLimits, RestrictedLocalExecutor
from .models import ModelResponse, OpenAICompatibleModel, ScriptedModel, ToolCall
from .process_tree import child_process_group_kwargs, run_with_tree_cleanup, terminate_process_tree
from .runtime import AgentRuntime, RunResult
from .session import RecoveryPoint, SessionProjection, SessionProjectionError, project_session
from .worktree import GoalWorktreeManager, GoalWorktreeRecord, WorktreeCleanup, WorktreeError, WorktreeManager, WorktreeRecord

__all__ = [
    "__version__",
    "AgentRuntime",
    "RunResult",
    "RecoveryPoint",
    "SessionProjection",
    "SessionProjectionError",
    "project_session",
    "CompactionError",
    "CompactionResult",
    "ContextCompactor",
    "DeterministicCompactor",
    "message_characters",
    "CompletionContract",
    "CompletionDecision",
    "CompletionEvidence",
    "EvidenceCompletionContract",
    "PermissiveCompletionContract",
    "ToolExecutionEvidence",
    "ContextBuilder",
    "Experience",
    "SearchContextBuilder",
    "RepoGraphContextBuilder",
    "RepoMapContextBuilder",
    "Event",
    "MemorySessionStore",
    "JsonlSessionStore",
    "ExecutionLimits",
    "RestrictedLocalExecutor",
    "DockerExecutor",
    "DryRunExecutor",
    "ModelResponse",
    "ToolCall",
    "ScriptedModel",
    "OpenAICompatibleModel",
    "child_process_group_kwargs",
    "terminate_process_tree",
    "run_with_tree_cleanup",
    "GoalWorktreeManager",
    "GoalWorktreeRecord",
    "WorktreeCleanup",
    "WorktreeError",
    "WorktreeManager",
    "WorktreeRecord",
]
