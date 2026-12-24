"""The shared interactive/headless Xi Agent Runtime."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
import hashlib
import json
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import uuid4

from .budget import BudgetExceeded, ModelCallBudget
from .completion import (
    CompletionContract,
    CompletionDecision,
    PatchReviewEvidence,
    VerificationEvidence,
    PermissiveCompletionContract,
    ToolExecutionEvidence,
    VerificationSpec,
    evidence_from_executions,
)
from .capability import (
    AUTHORIZATION_USER_APPROVAL,
    WORKSPACE_MUTATION,
    RunCapability,
    TaskMode,
    answer_tool_feedback,
    capability_deny_feedback,
    normalize_mode,
    tool_filter_for_mode,
)
from .compaction import (
    CompactionError,
    ContextCompactor,
    DeterministicCompactor,
)
from .context import DEFAULT_MAX_FILES, ContextBuilder, Experience, SearchContextBuilder
from .events import Event, JsonlSessionStore, SessionStore
from .executor import (
    RestrictedLocalExecutor,
    ToolResultVerificationExecutor,
    VerificationExecutor,
)
from .models import Model, ModelResponse, PROVIDER_CONTEXT_FIELDS, ToolCall
from .navigation import RepositoryNavigator
from .memory import MemoryError, MemoryIndex, MemoryStore, memory_index_budget
from .policy import Decision, DefaultPolicy, Policy, PolicyContext, PolicyDecision
from .provider_state import ProviderStateError
from .recall import (
    MAX_QUERY_CHARS,
    MAX_TOTAL_CHARS,
    RecallHit,
    canonical_entries,
    content_hash,
    redact_text,
    search,
)
from .recall_index import RecallIndex, RecallIndexError
from .session import SessionProjection
from .subagents import RuntimeToolExecutor, SubtaskContext, SubtaskManager
from .tools import ToolExecutor, ToolRegistry, ToolResult, default_tools


_MAX_RECALL_CALLS = 3
_MAX_RECALL_RUN_CHARS = 3_600
_MAX_RECALL_TRACE_BYTES = 50 * 1024 * 1024


@dataclass(slots=True)
class RunResult:
    run_id: str
    task: str
    text: str
    success: bool
    steps: int
    trace_events: list[Event] = field(default_factory=list)
    error: str | None = None
    session_id: str = ""
    completion_status: str = "unverified_complete"
    termination_reason: str = "completed"
    steps_used: int = 0
    completion_rejections: int = 0
    verification_attempts: int = 0
    repeated_failure_count: int = 0
    no_progress_steps: int = 0
    repeated_tool_failure_count: int = 0
    patch_review: PatchReviewEvidence | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    model_calls: int = 0


class AgentRuntime:
    """Run tasks through one model/tool/policy/executor loop.

    The public seam is :meth:`run`; CLI surfaces only provide adapters around
    it.  ``continue_session=True`` keeps the model conversation for an
    interactive session while a headless invocation starts with a clean task.
    """

    def __init__(
        self,
        model: Model,
        *,
        workspace: str | Path = ".",
        tools: ToolRegistry | Sequence[Any] | None = None,
        additional_tools: Sequence[Any] = (),
        additional_readonly_tools: Iterable[str] = (),
        policy: Policy | None = None,
        executor: ToolExecutor | None = None,
        session_store: SessionStore | None = None,
        context_builder: ContextBuilder | None = None,
        experience: Experience | None = None,
        completion_contract: CompletionContract | None = None,
        max_steps: int = 20,
        max_duration_seconds: float = 300.0,
        interactive: bool = False,
        auto_approve: bool = False,
        approval_callback: Callable[[str, Mapping[str, Any], PolicyDecision], bool] | None = None,
        max_observation_chars: int = 12_000,
        session_id: str | None = None,
        context_budget_chars: int | None = None,
        compactor: ContextCompactor | None = None,
        recall: str = "off",
        memory: str = "off",
        workspace_metadata: Mapping[str, Any] | None = None,
        patch_reviewer: Any | None = None,
        completion_rejection_budget: int = 3,
        repeated_failure_budget: int = 2,
        verification_executor: VerificationExecutor | None = None,
        no_progress_step_budget: int | None = None,
        repeated_tool_failure_budget: int | None = None,
        empty_reply_retry_budget: int = 2,
        mode: str = "auto",
        subagent_model_factory: Callable[[], Model] | None = None,
        max_model_calls: int | None = None,
        navigation_max_files: int | None = None,
    ) -> None:
        self.model = model
        self.workspace = Path(workspace).expanduser().resolve()
        if not self.workspace.exists() or not self.workspace.is_dir():
            raise ValueError(f"工作区不是目录: {self.workspace}")
        # Capability Gating v1: the mode only sets the per-Run capability
        # starting point. auto re-derives readonly per Run; implement explicitly
        # pre-authorizes side effects for each Run (spec 5.1 / 6.2), and the
        # Run mode is always re-derived at ``run()`` start, so Resume/Fork never
        # silently inherit a previous escalation (v1 resets per Run by design).
        self.mode = normalize_mode(mode)
        if subagent_model_factory is not None and not callable(subagent_model_factory):
            raise ValueError("subagent_model_factory 必须可调用")
        self.subagent_model_factory = subagent_model_factory
        self.subtasks: SubtaskManager | None = None
        self.max_model_calls = _budget(max_model_calls, "max_model_calls", minimum=1, allow_none=True)
        self.navigation_max_files = _budget(navigation_max_files, "navigation_max_files", minimum=1, allow_none=True)
        self.executor = executor if executor is not None else RestrictedLocalExecutor(self.workspace)
        self.policy = policy if policy is not None else DefaultPolicy()
        self.session_store = (
            session_store
            if session_store is not None
            else JsonlSessionStore(_default_trace_path(self.workspace))
        )
        self.context_builder = context_builder if context_builder is not None else SearchContextBuilder()
        if experience is not None and not isinstance(experience, Experience):
            raise ValueError("experience 必须是 Experience 或 None")
        self.experience = experience
        self.completion_contract = (
            completion_contract
            if completion_contract is not None
            else PermissiveCompletionContract()
        )
        self.max_steps = max(1, int(max_steps))
        self.max_duration_seconds = max(0.1, float(max_duration_seconds))
        self.interactive = interactive
        self.auto_approve = auto_approve
        self.approval_callback = approval_callback
        self.max_observation_chars = max(int(max_observation_chars), 256)
        self.context_budget_chars = _budget(
            context_budget_chars, "context_budget_chars", minimum=1, allow_none=True
        )
        self.recall_mode = _recall_mode(recall)
        self.recall_enabled = self.recall_mode == "on" or (
            self.recall_mode == "auto" and self.context_budget_chars is not None
        )
        self.memory_mode = _memory_mode(memory)
        self.memory_write_enabled = self.memory_mode == "write"
        self.memory_enabled = self.memory_mode in {"read", "write"}
        self.memory_store = (
            MemoryStore(self.workspace) if self.memory_enabled else None
        )
        if tools is None:
            self.tools = default_tools(
                subagents=subagent_model_factory is not None,
                recall=self.recall_enabled,
                memory=self.memory_enabled,
                memory_write=self.memory_write_enabled,
            )
        elif isinstance(tools, ToolRegistry):
            self.tools = tools
        else:
            self.tools = ToolRegistry(list(tools))
        for additional_tool in additional_tools:
            self.tools.register(additional_tool)
        self.additional_readonly_tools = frozenset(additional_readonly_tools)
        if self.recall_enabled and not any(
            definition.get("function", {}).get("name") == "recall"
            for definition in self.tools.definitions()
        ):
            # A caller-supplied registry may omit recall even when the mode
            # says it is available; do not advertise a tool that is not there.
            self.recall_enabled = False
        if self.memory_enabled and not any(
            definition.get("function", {}).get("name") == "read_memory"
            for definition in self.tools.definitions()
        ):
            self.memory_enabled = False
        if self.memory_write_enabled and not any(
            definition.get("function", {}).get("name") == "remember"
            for definition in self.tools.definitions()
        ):
            self.memory_write_enabled = False
        self.compactor = compactor if compactor is not None else DeterministicCompactor()
        self.workspace_metadata = _json_safe(dict(workspace_metadata or {}))
        self.completion_rejection_budget = _budget(
            completion_rejection_budget, "completion_rejection_budget", minimum=1
        )
        self.repeated_failure_budget = _budget(
            repeated_failure_budget, "repeated_failure_budget", minimum=1
        )
        self.no_progress_step_budget = _budget(
            no_progress_step_budget, "no_progress_step_budget", minimum=1, allow_none=True
        )
        self.repeated_tool_failure_budget = _budget(
            repeated_tool_failure_budget,
            "repeated_tool_failure_budget",
            minimum=1,
            allow_none=True,
        )
        self.empty_reply_retry_budget = _budget(
            empty_reply_retry_budget, "empty_reply_retry_budget", minimum=0
        )
        self.verification_executor = verification_executor or ToolResultVerificationExecutor(
            actual_executor=_adapter_name(self.executor),
            requested_image=getattr(self.executor, "image", None),
            fallback=False,
        )
        self.patch_reviewer = patch_reviewer
        self._worktree_created_emitted = False
        self._conversation: list[dict[str, Any]] = []
        self._conversation_meta: list[dict[str, Any]] = []
        self._provider_context_identity: str | None = None
        self._session_id = session_id or uuid4().hex
        self._session_parent_id: str | None = None
        self._forked_from: dict[str, str] | None = None
        self._recovered_from: dict[str, str] | None = None
        self._last_compaction_fingerprint: str | None = None

    @property
    def conversation(self) -> list[dict[str, Any]]:
        return deepcopy(self._conversation)

    @property
    def session_id(self) -> str:
        """Stable identity for the in-memory Session lineage."""

        return self._session_id

    def reset_conversation(self) -> None:
        self._conversation.clear()
        self._conversation_meta.clear()
        self._provider_context_identity = None
        self._last_compaction_fingerprint = None

    def _check_provider_identity(self, expected: str | None) -> None:
        if expected is not None and expected != getattr(self.model, "provider_context_identity", None):
            raise ValueError("提供方续接状态属于另一模型或端点；请使用原连接配置，或新开会话")

    def restore_session(self, projection: SessionProjection) -> None:
        """Restore conversation and lineage from the current session store.

        The store must already point at ``projection.source`` so the restored
        parent event exists in the same append-only event stream.
        """

        if projection.workspace != self.workspace:
            raise ValueError(
                "恢复会话的工作区与 Runtime 不一致: "
                f"{projection.workspace} != {self.workspace}"
            )
        stored_event_ids = {event.event_id for event in self.session_store.events}
        if projection.last_event_id not in stored_event_ids:
            raise ValueError("当前 session store 不包含待恢复 trace 的最后事件")
        self._check_provider_identity(projection.provider_context_identity)
        self._conversation = deepcopy(list(projection.messages))
        self._conversation_meta = _ledger_for_messages(
            self._conversation,
            getattr(projection, "message_event_ids", ()),
        )
        self._provider_context_identity = projection.provider_context_identity
        self._session_id = projection.session_id or projection.run_id
        self._session_parent_id = projection.last_event_id
        self._forked_from = None
        self._last_compaction_fingerprint = _messages_fingerprint(self._conversation)
        self._recovered_from = (
            {
                "trace": str(projection.source),
                "session_id": projection.session_id or projection.run_id,
                "run_id": projection.run_id,
                "event_id": projection.last_event_id,
                "state": projection.recovery.state,
                "checkpoint_event_id": projection.recovery.checkpoint_event_id,
            }
            if projection.recovery is not None
            else None
        )

    def fork_session(self, projection: SessionProjection) -> None:
        """Seed a new Session from historical context in another Trace.

        Unlike :meth:`restore_session`, Fork keeps no cross-Trace parent link
        and never reuses the source Session identity. The source location is
        recorded once on the new Trace's first ``run_started`` event.
        """

        if projection.workspace != self.workspace:
            raise ValueError(
                "分叉会话的工作区与 Runtime 不一致: "
                f"{projection.workspace} != {self.workspace}"
            )
        if any(True for _event in self.session_store.events):
            raise ValueError("fork 必须写入空的新 trace")
        self._check_provider_identity(projection.provider_context_identity)
        self._conversation = deepcopy(list(projection.messages))
        self._conversation_meta = _ledger_for_messages(
            self._conversation,
            getattr(projection, "message_event_ids", ()),
        )
        self._provider_context_identity = projection.provider_context_identity
        self._session_id = uuid4().hex
        self._session_parent_id = None
        self._recovered_from = None
        self._last_compaction_fingerprint = _messages_fingerprint(self._conversation)
        self._forked_from = {
            "trace": str(projection.source),
            "session_id": projection.session_id or projection.run_id,
            "run_id": projection.run_id,
            "event_id": projection.last_event_id,
        }

    def _run_recall(
        self,
        arguments: Mapping[str, Any],
        *,
        message_ledger: Sequence[Mapping[str, Any]],
        emit: Callable[..., Event],
        state: dict[str, int] | None = None,
        cache: dict[Any, Any] | None = None,
        current_messages: Sequence[Mapping[str, Any]] | None = None,
    ) -> ToolResult:
        if set(arguments) - {"query", "group", "offset", "limit"}:
            raise ValueError("recall 包含未支持的参数")
        has_query = arguments.get("query") is not None
        has_group = arguments.get("group") is not None
        if has_query == has_group:
            raise ValueError("query 与 group 必须二选一")
        query = arguments.get("query")
        if has_query:
            if not isinstance(query, str):
                raise ValueError("query 必须是文本")
            query = query.strip()
            if not query:
                raise ValueError("query 不能为空")
            if len(query) > MAX_QUERY_CHARS:
                raise ValueError(f"query 不能超过 {MAX_QUERY_CHARS} 字符")
        group = arguments.get("group")
        if has_group:
            if isinstance(group, bool) or not isinstance(group, int) or group < 1:
                raise ValueError("group 必须是 >=1 的整数")
        offset = arguments.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset 必须是 >=0 的整数")
        limit = arguments.get("limit", 5)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5:
            raise ValueError("limit 必须在 1–5 之间")

        remaining = _MAX_RECALL_RUN_CHARS
        if state is not None:
            remaining = max(0, _MAX_RECALL_RUN_CHARS - int(state.get("chars", 0)))
            if int(state.get("calls", 0)) >= _MAX_RECALL_CALLS or remaining <= 0:
                output = {
                    "hits": [],
                    "budget_exhausted": True,
                    "message": "recall 预算已用尽（每次 Run 最多 3 次、合计 3,600 字符）。",
                }
                emit(
                    "recall_called",
                    {
                        "query": redact_text(query) if has_query else None,
                        "group": group if has_group else None,
                        "budget_exhausted": True,
                        "chars": 0,
                    },
                )
                return ToolResult(
                    output=json.dumps(output, ensure_ascii=False),
                    success=False,
                )

        trace_path = getattr(self.session_store, "path", None)
        trace_size: int | None = None
        if has_query and trace_path is not None:
            try:
                trace_size = Path(trace_path).stat().st_size
            except OSError:
                trace_size = None

        current_ids = {
            meta.get("event_id")
            for meta in message_ledger
            if isinstance(meta, Mapping) and isinstance(meta.get("event_id"), str)
        }
        current_hashes = {
            content_hash(str(message.get("content") or ""))
            for message in (current_messages or ())
            if str(message.get("content") or "").strip()
        }
        source_trace = str(trace_path) if trace_path is not None else None

        if (
            has_query
            and trace_path is not None
            and trace_size is not None
            and trace_size > _MAX_RECALL_TRACE_BYTES
        ):
            assert isinstance(query, str)
            return self._run_indexed_recall(
                query=query,
                offset=offset,
                limit=limit,
                remaining=remaining,
                trace_path=trace_path,
                current_ids=current_ids,
                current_hashes=current_hashes,
                source_trace=source_trace,
                emit=emit,
                state=state,
            )

        events = list(self.session_store.events)

        if has_query:
            assert isinstance(query, str)
            cache_key = _recall_cache_key(self.session_store, events)
            cached = cache.get(cache_key) if cache is not None else None
            if cached is None:
                cached = canonical_entries(events)
                if cache is not None:
                    cache[cache_key] = cached
            entries, scan_truncated = cached
            result = search(
                entries,
                query,
                offset=offset,
                limit=limit,
                max_chars=min(MAX_TOTAL_CHARS, remaining),
                exclude_event_ids=current_ids,
                exclude_hashes=current_hashes,
                scan_truncated=scan_truncated,
            )
            hits = [_recall_hit_payload(hit) for hit in result.hits]
            chars = sum(len(str(hit.get("snippet") or "")) for hit in hits)
            query_redacted = redact_text(query)
            query_sha256 = hashlib.sha256(query.encode("utf-8")).hexdigest()
            output = {
                "query": query_redacted,
                "offset": offset,
                "limit": limit,
                "source_trace": source_trace,
                "hits": hits,
                "next_offset": result.next_offset,
                "truncated": result.truncated,
                "scan_truncated": result.scan_truncated,
                "total": result.total,
                "message": (
                    f"查询命中 {result.total} 条，返回 {len(hits)} 条。"
                    if hits
                    else f"未命中（已搜索 {len(entries)} 条 canonical 条目）。"
                ),
            }
            if result.scan_truncated:
                output["message"] += " 注意：Trace 条目超过扫描上限，尾部未搜索。"
            emit(
                "recall_called",
                {
                    "query": query_redacted,
                    "query_sha256": query_sha256,
                    "offset": offset,
                    "limit": limit,
                    "hit_event_ids": [
                        hit.get("source_event_id") for hit in hits
                    ],
                    "chars": chars,
                    "truncated": result.truncated,
                    "scan_truncated": result.scan_truncated,
                    "total": result.total,
                    "next_offset": result.next_offset,
                    "budget_remaining": max(0, remaining - chars),
                },
            )
            if state is not None:
                state["calls"] = int(state.get("calls", 0)) + 1
                state["chars"] = int(state.get("chars", 0)) + chars
            return ToolResult(
                output=json.dumps(output, ensure_ascii=False),
                metadata={"query_sha256": query_sha256, "hits": len(hits)},
            )

        # Group numbers are local to one compaction.  Prefer the newest
        # manifest that contains the requested group; resolving an older
        # compaction needs a compaction id, which is M1b scope.
        manifests = [
            event
            for event in events
            if event.type == "context_compacted"
            and isinstance(event.payload.get("manifest"), Mapping)
        ]
        selected_entry: Mapping[str, Any] | None = None
        selected_event: Event | None = None
        for event in reversed(manifests):
            manifest = event.payload["manifest"]
            for entry in manifest.get("dropped_groups", []) or []:
                if isinstance(entry, Mapping) and entry.get("group") == group:
                    selected_entry = entry
                    selected_event = event
                    break
            if selected_entry is not None:
                break

        if selected_entry is None or selected_event is None:
            output = {
                "group": group,
                "offset": offset,
                "limit": limit,
                "hits": [],
                "next_offset": None,
                "truncated": False,
                "manifest_available": bool(manifests),
                "message": (
                    "manifest 不可用：该 Trace 可能由旧版本产生，或还没有发生压缩。"
                    if not manifests
                    else f"未找到第 {group} 组的压缩记录。"
                ),
            }
            emit(
                "recall_called",
                {
                    "group": group,
                    "offset": offset,
                    "limit": limit,
                    "hit_event_ids": [],
                    "chars": 0,
                    "truncated": False,
                    "manifest_available": bool(manifests),
                },
            )
            return ToolResult(output=json.dumps(output, ensure_ascii=False))

        event_by_id = {event.event_id: event for event in events}
        roles = list(selected_entry.get("roles") or [])
        event_ids = list(selected_entry.get("event_ids") or [])
        items: list[dict[str, Any]] = []
        for index, event_id in enumerate(event_ids):
            role = roles[index] if index < len(roles) else "unknown"
            if isinstance(event_id, str) and event_id in current_ids:
                continue
            if not isinstance(event_id, str) or not event_id or event_id not in event_by_id:
                items.append(
                    {
                        "source_event_id": event_id if isinstance(event_id, str) else None,
                        "observed_in_event_id": selected_event.event_id,
                        "group": group,
                        "step": _step_from_entry(selected_entry),
                        "role": role,
                        "type": None,
                        "snippet": "",
                        "available": False,
                        "message": "该消息没有可解析的 source event；旧 Trace 未记录 ledger。",
                    }
                )
                continue
            event = event_by_id[event_id]
            event_role, content = _recall_event_content(event)
            snippet_limit = min(240, max(1, remaining))
            snippet, clipped = _clip_recall_text(content, snippet_limit)
            snippet = redact_text(snippet)
            items.append(
                {
                    "source_event_id": event_id,
                    "observed_in_event_id": selected_event.event_id,
                    "group": group,
                    "step": event.payload.get("step"),
                    "role": role if role != "unknown" else event_role,
                    "type": event.type,
                    "snippet": snippet,
                    "available": True,
                    "truncated": clipped,
                }
            )

        page = items[offset : offset + limit]
        hits: list[dict[str, Any]] = []
        total_chars = 0
        max_chars = min(MAX_TOTAL_CHARS, remaining)
        for item in page:
            length = len(str(item.get("snippet") or ""))
            if total_chars + length > max_chars:
                break
            hits.append(item)
            total_chars += length
        truncated = len(hits) < len(page) and bool(page)
        next_offset = offset + len(hits)
        if next_offset >= len(items):
            next_offset = None
        output = {
            "group": group,
            "offset": offset,
            "limit": limit,
            "source_trace": source_trace,
            "hits": hits,
            "next_offset": next_offset,
            "truncated": truncated,
            "manifest_available": True,
            "message": (
                f"第 {group} 组共 {len(items)} 条可回查消息；本次返回 {len(hits)} 条。"
                if hits
                else f"第 {group} 组没有可返回的消息（可能已在当前上下文）。"
            ),
        }
        emit(
            "recall_called",
            {
                "group": group,
                "offset": offset,
                "limit": limit,
                "hit_event_ids": [item.get("source_event_id") for item in hits],
                "chars": total_chars,
                "truncated": truncated,
                "next_offset": next_offset,
                "budget_remaining": max(0, remaining - total_chars),
            },
        )
        if state is not None:
            state["calls"] = int(state.get("calls", 0)) + 1
            state["chars"] = int(state.get("chars", 0)) + total_chars
        return ToolResult(
            output=json.dumps(output, ensure_ascii=False),
            metadata={"group": group, "hits": len(hits)},
        )

    def _run_indexed_recall(
        self,
        *,
        query: str,
        offset: int,
        limit: int,
        remaining: int,
        trace_path: Any,
        current_ids: set[str],
        current_hashes: set[str],
        source_trace: str | None,
        emit: Callable[..., Event],
        state: dict[str, int] | None,
    ) -> ToolResult:
        query_redacted = redact_text(query)
        query_sha256 = hashlib.sha256(query.encode("utf-8")).hexdigest()
        try:
            with RecallIndex(self.workspace) as index:
                if not index.available:
                    raise RecallIndexError(index.error or "FTS5 索引不可用")
                sync = index.sync_trace_file(trace_path)
                result = index.search(
                    query,
                    offset=offset,
                    limit=limit,
                    max_chars=min(MAX_TOTAL_CHARS, remaining),
                    exclude_event_ids=current_ids,
                    exclude_hashes=current_hashes,
                    trace=trace_path,
                )
        except RecallIndexError as exc:
            output = {
                "query": query_redacted,
                "hits": [],
                "indexed": False,
                "error": "index_unavailable",
                "message": f"Trace 过大，FTS5 索引不可用：{exc}",
            }
            emit(
                "recall_called",
                {
                    "query": query_redacted,
                    "query_sha256": query_sha256,
                    "indexed": False,
                    "chars": 0,
                    "error": "index_unavailable",
                },
            )
            return ToolResult(
                output=json.dumps(output, ensure_ascii=False),
                success=False,
            )
        hits = [_recall_hit_payload(hit) for hit in result.hits]
        chars = sum(len(str(hit.get("snippet") or "")) for hit in hits)
        scan_truncated = bool(result.scan_truncated or sync.get("truncated"))
        output = {
            "query": query_redacted,
            "offset": offset,
            "limit": limit,
            "source_trace": source_trace,
            "indexed": True,
            "trace_entries": int(sync.get("entries", 0)),
            "hits": hits,
            "next_offset": result.next_offset,
            "truncated": result.truncated,
            "scan_truncated": scan_truncated,
            "total": result.total,
            "message": (
                f"索引命中 {result.total} 条，返回 {len(hits)} 条。"
                if hits
                else f"未命中（索引了 {int(sync.get('entries', 0))} 条 canonical 条目）。"
            ),
        }
        if scan_truncated:
            output["message"] += " 注意：索引条目超过上限，尾部未索引。"
        emit(
            "recall_called",
            {
                "query": query_redacted,
                "query_sha256": query_sha256,
                "offset": offset,
                "limit": limit,
                "indexed": True,
                "trace_entries": int(sync.get("entries", 0)),
                "hit_event_ids": [hit.get("source_event_id") for hit in hits],
                "chars": chars,
                "truncated": result.truncated,
                "scan_truncated": scan_truncated,
                "total": result.total,
                "next_offset": result.next_offset,
                "budget_remaining": max(0, remaining - chars),
            },
        )
        if state is not None:
            state["calls"] = int(state.get("calls", 0)) + 1
            state["chars"] = int(state.get("chars", 0)) + chars
        return ToolResult(
            output=json.dumps(output, ensure_ascii=False),
            metadata={"query_sha256": query_sha256, "hits": len(hits), "indexed": True},
        )

    def _run_memory_read(
        self,
        arguments: Mapping[str, Any],
        *,
        emit: Callable[..., Event],
    ) -> ToolResult:
        if set(arguments) - {"id"}:
            raise ValueError("read_memory 包含未支持的参数")
        item_id = arguments.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("id 不能为空")
        item_id = item_id.strip()
        if len(item_id) > 120:
            raise ValueError("id 不能超过 120 字符")
        if self.memory_store is None:
            return ToolResult(
                output=json.dumps(
                    {"id": item_id, "error": "memory_disabled"},
                    ensure_ascii=False,
                ),
                success=False,
            )
        item = self.memory_store.get(item_id)
        if item is None or not item.index_eligible:
            return ToolResult(
                output=json.dumps(
                    {"id": item_id, "error": "memory_not_found"},
                    ensure_ascii=False,
                ),
                success=False,
            )
        emit(
            "memory_read",
            {
                "id": item.id,
                "text_sha256": hashlib.sha256(item.text.encode("utf-8")).hexdigest(),
                "status": item.status,
                "source": item.source,
                "evidence": item.evidence,
            },
        )
        return ToolResult(
            output=self.memory_store.render_entry(item),
            metadata={"id": item.id, "kind": item.kind},
        )

    def _run_remember(
        self,
        arguments: Mapping[str, Any],
        *,
        emit: Callable[..., Event],
    ) -> ToolResult:
        allowed = {
            "kind",
            "text",
            "slot",
            "supersedes",
            "paths",
            "applies_when",
            "source_event_ids",
        }
        if set(arguments) - allowed:
            raise ValueError("remember 包含未支持的参数")
        kind = arguments.get("kind")
        if kind not in {"command", "constraint", "decision", "pitfall", "fact"}:
            raise ValueError("kind 必须是 command/constraint/decision/pitfall/fact")
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text 不能为空")
        if len(text.encode("utf-8")) > 4_096:
            raise ValueError("text 不能超过 4096 字节")
        slot = arguments.get("slot") or ""
        supersedes = arguments.get("supersedes") or ""
        applies_when = arguments.get("applies_when") or ""
        if not isinstance(slot, str) or len(slot) > 64:
            raise ValueError("slot 必须是最多 64 字符的文本")
        if not isinstance(supersedes, str) or len(supersedes) > 64:
            raise ValueError("supersedes 必须是最多 64 字符的文本")
        if not isinstance(applies_when, str) or len(applies_when) > 300:
            raise ValueError("applies_when 必须是最多 300 字符的文本")
        raw_paths = arguments.get("paths") or []
        if (
            not isinstance(raw_paths, list)
            or len(raw_paths) > 16
            or any(not isinstance(value, str) or len(value) > 200 for value in raw_paths)
        ):
            raise ValueError("paths 必须是最多 16 个、每个最多 200 字符的文本")
        raw_event_ids = arguments.get("source_event_ids") or []
        if (
            not isinstance(raw_event_ids, list)
            or len(raw_event_ids) > 8
            or any(not isinstance(value, str) or not value for value in raw_event_ids)
        ):
            raise ValueError("source_event_ids 必须是最多 8 个非空字符串")
        if self.memory_store is None or not self.memory_write_enabled:
            return ToolResult(
                output=json.dumps(
                    {"error": "memory_write_disabled", "message": "当前未开启工作区记忆写入"},
                    ensure_ascii=False,
                ),
                success=False,
            )
        if raw_event_ids:
            known = {event.event_id for event in self.session_store.events}
            unknown = [value for value in raw_event_ids if value not in known]
            if unknown:
                return ToolResult(
                    output=json.dumps(
                        {
                            "error": "unknown_source_event",
                            "message": "source_event_ids 必须来自当前 Trace",
                            "unknown": unknown,
                        },
                        ensure_ascii=False,
                    ),
                    success=False,
                )
        item_id = f"{kind}-{hashlib.sha256((kind + chr(10) + text).encode('utf-8')).hexdigest()[:8]}"
        source_trace = str(getattr(self.session_store, "path", "")) or ""
        try:
            item = self.memory_store.remember(
                item_id=item_id,
                kind=kind,
                text=text,
                slot=slot,
                supersedes=supersedes,
                paths=raw_paths,
                applies_when=applies_when,
                source_trace=source_trace,
                source_event_ids=raw_event_ids,
            )
        except MemoryError as exc:
            emit(
                "memory_rejected",
                {"kind": kind, "reason": str(exc), "source": "model"},
            )
            return ToolResult(
                output=json.dumps(
                    {"error": "memory_write_failed", "message": str(exc)},
                    ensure_ascii=False,
                ),
                success=False,
            )
        emit(
            "memory_written",
            {
                "id": item.id,
                "kind": item.kind,
                "status": item.status,
                "source": item.source,
                "evidence": item.evidence,
                "text_sha256": hashlib.sha256(item.text.encode("utf-8")).hexdigest(),
                "source_event_ids": list(item.source_event_ids),
            },
        )
        return ToolResult(
            output=json.dumps(
                {
                    "id": item.id,
                    "status": item.status,
                    "indexed": False,
                    "message": "已写入候选；用 xi memory pending 查看，用 xi memory approve <id> 提升后才进入索引。",
                },
                ensure_ascii=False,
            ),
            metadata={"id": item.id, "kind": item.kind, "status": item.status},
        )

    def close(self) -> None:
        self.session_store.close()

    def __enter__(self) -> "AgentRuntime":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def run(
        self,
        task: str,
        *,
        interactive: bool | None = None,
        continue_session: bool = False,
        approval_callback: Callable[[str, Mapping[str, Any], PolicyDecision], bool] | None = None,
        _subtask: SubtaskContext | None = None,
    ) -> RunResult:
        """Execute one task and return a stable result object."""

        task = str(task).strip()
        if not task:
            raise ValueError("任务不能为空")
        is_interactive = self.interactive if interactive is None else interactive
        approve = approval_callback or self.approval_callback
        is_session_run = bool(continue_session)
        forked_from = deepcopy(self._forked_from)
        recovered_from = deepcopy(self._recovered_from)
        is_fork_run = forked_from is not None
        # Every user turn is a distinct Run. Resume/Recovery reuse the Session
        # identity and prior event; the first Fork Run starts a new causal root.
        run_id = uuid4().hex
        run_capability = RunCapability.start(
            self.mode,
            memory_write=self.memory_write_enabled,
        )
        session_parent_id = self._session_parent_id if is_session_run else None
        run_events: list[Event] = []
        total_usage: dict[str, Any] = {}
        subtasks: SubtaskManager | None = None
        self.subtasks = None
        own_model_calls = 0
        optional_readonly = set()
        if self.memory_enabled:
            optional_readonly.add("read_memory")
        if self.recall_enabled:
            optional_readonly.add("recall")
        if _subtask is not None:
            optional_readonly.add("repo_nav")
        elif self.subagent_model_factory is not None:
            optional_readonly.update(("repo_nav", "delegate_task", "manage_subtask"))
        visible_tool_filter = tool_filter_for_mode(
            run_capability.mode,
            is_interactive,
            additional_readonly_tools=self.additional_readonly_tools | optional_readonly,
        )

        def visible_definitions() -> list[Mapping[str, Any]]:
            definitions = self.tools.definitions()
            if not self.recall_enabled:
                definitions = [
                    definition
                    for definition in definitions
                    if definition.get("function", {}).get("name") != "recall"
                ]
            if not self.memory_enabled:
                definitions = [
                    definition
                    for definition in definitions
                    if definition.get("function", {}).get("name") != "read_memory"
                ]
            if not self.memory_write_enabled:
                definitions = [
                    definition
                    for definition in definitions
                    if definition.get("function", {}).get("name") != "remember"
                ]
            if visible_tool_filter is None:
                return definitions
            return [
                definition
                for definition in definitions
                if definition.get("function", {}).get("name") in visible_tool_filter
            ]

        started_at = time.monotonic()
        paused_seconds = 0.0
        budget = _subtask.budget if _subtask is not None else (
            ModelCallBudget(self.max_model_calls or self.max_steps, self.max_duration_seconds)
            if self.subagent_model_factory is not None or self.max_model_calls is not None else None
        )
        navigator = _subtask.navigator if _subtask is not None else RepositoryNavigator(
            self.workspace,
            max_files=self.navigation_max_files or getattr(self.context_builder, "max_files", DEFAULT_MAX_FILES),
        )

        def check_execution_active() -> None:
            if budget is not None:
                budget.check_active()
            if _subtask is not None and _subtask.cancellation is not None:
                _subtask.cancellation.check_active()

        def emit(
            event_type: str,
            payload: Mapping[str, Any] | None = None,
            *,
            parent_id: str | None = None,
            usage: Mapping[str, Any] | None = None,
            provider_messages: Sequence[Mapping[str, Any]] | None = None,
        ) -> Event:
            payload = dict(payload or {})
            if event_type == "subtask_finished":
                # A task's terminal delivery owns accounting. Queries are free.
                _merge_usage(total_usage, payload.get("usage", {}))
            if event_type in {"run_finished", "run_failed"}:
                if subtasks is not None:
                    subtasks.close(reason=str(payload.get("termination_reason", event_type)), parent_event_id=parent_id)
                payload["own_model_calls"] = own_model_calls
                payload["model_calls"] = budget.calls if budget is not None and _subtask is None else own_model_calls
                if budget is not None:
                    payload["model_call_budget"] = budget.snapshot()
                usage = dict(total_usage)
            event = Event(
                type=event_type,
                run_id=run_id,
                session_id=self._session_id,
                parent_id=parent_id,
                payload=_json_safe(dict(payload or {})),
                usage=_json_safe(dict(usage)) if usage else None,
            )
            if provider_messages is not None and _has_provider_context(provider_messages):
                self._check_provider_identity(self._provider_context_identity)
                event.payload["provider_state_workspace"] = str(self.workspace)
                identity = getattr(self.model, "provider_context_identity", None)
                if identity is not None:
                    event.payload["provider_context_identity"] = identity
                save_state = getattr(self.session_store, "save_provider_context", None)
                if save_state is not None:
                    try:
                        reference = save_state(event, provider_messages)
                        if reference is not None:
                            event.payload["provider_state_ref"] = reference
                    except ProviderStateError:
                        # Keep the response's usage receipt even when state
                        # persistence fails, then stop before tool execution.
                        event.payload["provider_state_unavailable"] = True
                        self.session_store.append(event)
                        run_events.append(event)
                        raise
            self.session_store.append(event)
            run_events.append(event)
            return event

        last_model_event_id: str | None = None

        def request_model(messages, definitions, *, step, parent_id) -> tuple[ModelResponse, Event]:
            nonlocal own_model_calls, last_model_event_id
            last_model_event_id = parent_id
            while True:
                check_execution_active()
                if _has_provider_context(messages):
                    self._check_provider_identity(self._provider_context_identity)
                else:
                    self._provider_context_identity = None
                if self.max_model_calls is not None and own_model_calls >= self.max_model_calls:
                    raise BudgetExceeded("model_call_budget_exhausted", "达到当前 Agent 的模型调用上限")
                if budget is not None:
                    budget.acquire(
                        reserve=_subtask.parent_reserve if _subtask is not None else 0,
                        cancellation=_subtask.cancellation if _subtask is not None else None,
                    )
                elif time.monotonic() - started_at - paused_seconds >= self.max_duration_seconds:
                    raise BudgetExceeded("time_budget_exhausted", "达到运行时间上限")
                own_model_calls += 1
                request_event = emit(
                    "model_requested",
                    {
                        "step": step,
                        "message_count": len(messages),
                        "message_event_ids": _message_event_ids(message_ledger, len(messages)),
                        "tool_count": len(definitions),
                        "messages": _trace_messages(messages, self.max_observation_chars),
                        **({"provider_context_omitted": True} if _has_provider_context(messages) else {}),
                        "tools": [definition.get("function", {}).get("name", "") for definition in definitions],
                        **getattr(self.model, "trace_metadata", {}),
                    },
                    parent_id=parent_id,
                    provider_messages=messages,
                )
                last_model_event_id = request_event.event_id
                stream_setter = getattr(self.model, "set_stream_observer", None)

                def check_stream_active():
                    check_execution_active()
                    if budget is None and time.monotonic() - started_at - paused_seconds >= self.max_duration_seconds:
                        raise BudgetExceeded("time_budget_exhausted", "达到运行时间上限")

                def stream_progress(kind, payload):
                    check_stream_active()
                    details = dict(payload)
                    if "text" in details:
                        details["text"] = _clip(details["text"], self.max_observation_chars)
                    emit(kind, {"step": step, **details}, parent_id=request_event.event_id)

                if callable(stream_setter):
                    stream_setter(stream_progress, check_active=check_stream_active)
                try:
                    response = ModelResponse.from_value(self.model.complete(messages, definitions))
                    if response.provider_context:
                        self._provider_context_identity = getattr(self.model, "provider_context_identity", None)
                    return response, request_event
                except BaseException as exc:
                    failed_usage = getattr(exc, "usage", {}) or {}
                    _merge_usage(total_usage, failed_usage)
                    failed_request = emit(
                        "model_request_failed",
                        {"step": step, "error": str(exc), **getattr(self.model, "trace_metadata", {}),
                         **({"timing": exc.timing} if getattr(exc, "timing", None) else {})},
                        parent_id=request_event.event_id,
                        usage=failed_usage,
                    )
                    last_model_event_id = failed_request.event_id
                    if not isinstance(exc, Exception) or isinstance(exc, BudgetExceeded):
                        raise
                    advance = getattr(self.model, "advance_after_error", None)
                    switch = advance(exc) if callable(advance) else None
                    if switch is None:
                        raise
                    switched = emit("model_failover", switch, parent_id=failed_request.event_id)
                    last_model_event_id = parent_id = switched.event_id
                finally:
                    if callable(stream_setter):
                        stream_setter(None)

        def resolve_approval(
            call: ToolCall,
            decision: PolicyDecision,
            policy_event: Event,
        ) -> tuple[PolicyDecision, Event]:
            """Resolve one ASK without changing the Run's capability state."""

            nonlocal paused_seconds
            emit(
                "approval_requested",
                {"call_id": call.id, "tool": call.name, "arguments": call.arguments},
                parent_id=policy_event.event_id,
            )
            approved = self.auto_approve
            approval_error: str | None = None
            if not approved and is_interactive and approve is not None:
                approval_wait_started = time.monotonic()
                try:
                    with budget.paused() if budget is not None else nullcontext():
                        approved = bool(approve(call.name, call.arguments, decision))
                except Exception as exc:
                    approval_error = str(exc)
                    approved = False
                finally:
                    waited = time.monotonic() - approval_wait_started
                    paused_seconds += waited
            if approved:
                reason = "人工确认通过"
            elif approval_error:
                reason = f"确认流程失败: {approval_error}"
            else:
                reason = "未获得人工确认"
            decision = PolicyDecision(
                Decision.ALLOW if approved else Decision.DENY,
                reason,
                "approval",
            )
            policy_event = emit(
                "policy_decided",
                {
                    "call_id": call.id,
                    "tool": call.name,
                    "decision": decision.decision.value,
                    "reason": decision.reason,
                    "rule": decision.rule,
                },
                parent_id=policy_event.event_id,
            )
            return decision, policy_event

        context_strategy = _adapter_name(self.context_builder, attribute="strategy")
        completion_contract_name = _adapter_name(self.completion_contract)
        context_error: Exception | None = None
        memory_index: MemoryIndex | None = None
        try:
            if continue_session and self._conversation:
                messages = [dict(item) for item in self._conversation]
                context_characters = sum(
                    len(str(message.get("content", "")))
                    for message in messages
                    if message.get("role") == "system"
                )
            else:
                system = self.context_builder.build(task, self.workspace)
                if self.experience is not None:
                    system = system + "\n\n" + self.experience.render()
                if self.memory_enabled and self.memory_store is not None:
                    try:
                        memory_index = self.memory_store.render_index_details(
                            max_bytes=memory_index_budget()
                        )
                    except MemoryError:
                        memory_index = None
                    if memory_index is not None and memory_index.text:
                        system = system + "\n\n" + memory_index.text
                if self.recall_enabled:
                    system = system + (
                        "\n\n较早历史可能被压缩。压缩摘要会给出组号与可回查实体；"
                        "可用 recall(group=N, offset=0) 精确展开被省略的消息，"
                        "或用 recall(query=\"...\") 按关键词搜索。"
                        "结果带 source_event_id，只是线索；使用前用当前代码或测试核实。"
                    )
                messages = [{"role": "system", "content": system}]
                context_characters = len(system)
        except Exception as exc:
            messages = []
            context_characters = 0
            context_error = exc

        if continue_session and self._conversation and len(self._conversation_meta) == len(messages):
            message_ledger = deepcopy(self._conversation_meta)
        else:
            message_ledger = _ledger_for_messages(messages)
        recall_state: dict[str, int] = {"calls": 0, "chars": 0}
        recall_cache: dict[tuple[Any, ...], Any] = {}

        started_payload: dict[str, Any] = {
            "task": task,
            "workspace": str(self.workspace),
            "executor": _adapter_name(self.executor),
            "interactive": is_interactive,
            "max_steps": self.max_steps,
            "context_strategy": context_strategy,
            "context_characters": context_characters,
            "completion_contract": completion_contract_name,
            "recall_mode": self.recall_mode,
            "recall_available": self.recall_enabled,
            "memory_mode": self.memory_mode,
            "memory_available": bool(memory_index and memory_index.text),
            "memory_write_available": self.memory_write_enabled,
            "memory_index_sha256": (
                memory_index.sha256 if memory_index and memory_index.text else None
            ),
            "workspace_id": (
                self.memory_store.workspace_id
                if self.memory_enabled and self.memory_store is not None
                else None
            ),
            "session_continued": bool(
                is_session_run and self._conversation and not is_fork_run
            ),
        }
        started_payload.update(_completion_contract_metadata(self.completion_contract))
        if self.experience is not None:
            started_payload["experience"] = self.experience.metadata()
        started_payload["verification_environment"] = _verification_executor_metadata(
            self.verification_executor
        )
        started_payload.update(_model_budget_metadata(self.model))
        map_selection = _context_map_selection(self.context_builder)
        if map_selection is not None:
            started_payload["map_selection"] = map_selection
        # Capability Gating v1 trace contract (spec section 8).
        started_payload.update(run_capability.snapshot())
        if budget is not None:
            started_payload["model_call_budget"] = budget.snapshot()
        if _subtask is not None:
            started_payload["subtask"] = _subtask.metadata()
        elif self.subagent_model_factory is not None:
            started_payload["subagents"] = {"profiles": ["explorer", "reviewer"], "max_depth": 1, "max_tasks": 4}
        if self.no_progress_step_budget is not None:
            started_payload["no_progress_step_budget"] = self.no_progress_step_budget
        if self.repeated_tool_failure_budget is not None:
            started_payload["repeated_tool_failure_budget"] = self.repeated_tool_failure_budget
        if self.workspace_metadata:
            started_payload.update(self.workspace_metadata)
        if forked_from is not None:
            started_payload["forked_from"] = forked_from
        if recovered_from is not None:
            started_payload["recovered_from"] = recovered_from
        if self.context_budget_chars is not None:
            started_payload["context_budget_chars"] = self.context_budget_chars
        started = emit(
            "run_started",
            started_payload,
            parent_id=session_parent_id,
        )
        lifecycle_event: Event | None = None
        if (
            self.workspace_metadata.get("workspace_mode") == "worktree"
            and not self._worktree_created_emitted
        ):
            lifecycle_event_type = self.workspace_metadata.get("workspace_event_type")
            if lifecycle_event_type not in {"worktree_created", "worktree_reused"}:
                lifecycle_event_type = "worktree_created"
            lifecycle_event = emit(
                lifecycle_event_type,
                dict(self.workspace_metadata),
                parent_id=started.event_id,
            )
            self._worktree_created_emitted = True
        if memory_index is not None and memory_index.text:
            emit(
                "memory_injected",
                {
                    "ids": list(memory_index.ids),
                    "chars": len(memory_index.text),
                    "sha256": memory_index.sha256,
                    "omitted": dict(memory_index.omitted),
                    "workspace_id": (
                        self.memory_store.workspace_id
                        if self.memory_store is not None
                        else None
                    ),
                },
                parent_id=started.event_id,
            )
        if is_fork_run:
            self._forked_from = None
        if recovered_from is not None:
            self._recovered_from = None

        if context_error is not None:
            return self._failed(
                emit,
                run_events,
                run_id,
                task,
                0,
                f"运行时异常: {context_error}",
                parent_id=started.event_id,
                continue_session=is_session_run,
                messages=messages,
            )

        if self.subagent_model_factory is not None and _subtask is None:
            assert budget is not None
            trace_path = getattr(self.session_store, "path", None)
            subtasks = SubtaskManager(
                model_factory=self.subagent_model_factory,
                parent_model=self.model,
                workspace=self.workspace,
                policy=self.policy,
                mode=run_capability.mode.value,
                executor=self.executor,
                run_id=run_id,
                session_id=self._session_id,
                budget=budget,
                navigator=navigator,
                trace_path=Path(trace_path) if trace_path is not None else None,
                emit=emit,
                max_output_chars=self.max_observation_chars,
                root_task=task,
            )
            self.subtasks = subtasks
        runtime_policy = subtasks.policy if subtasks is not None else self.policy
        step = 0
        try:
            def append_message(
                message: dict[str, Any],
                *,
                event_id: str | None,
                step_value: int | None,
                type_: str,
            ) -> None:
                messages.append(message)
                message_ledger.append(
                    {
                        "role": message.get("role"),
                        "event_id": event_id,
                        "step": step_value,
                        "type": type_,
                    }
                )

            append_message(
                {"role": "user", "content": task},
                event_id=started.event_id,
                step_value=0,
                type_="run_started",
            )
            tool_definitions = visible_definitions()
            final_text = ""
            execution_evidence: list[ToolExecutionEvidence] = []
            verification_evidence: list[VerificationEvidence] = []
            completion_rejections = 0
            verification_repeat_count = 0
            last_verification_failure_fingerprint: str | None = None
            no_progress_steps = 0
            repeated_tool_failure_count = 0
            last_tool_failure_fingerprint: str | None = None
            last_observation_fingerprint: str | None = None
            patch_review: PatchReviewEvidence | None = None
            verification_spec = _verification_spec(self.completion_contract)
            turn_parent_id = lifecycle_event.event_id if lifecycle_event else started.event_id

            for step in range(1, self.max_steps + 1):
                if subtasks is not None:
                    subtasks.poll()
                check_execution_active()
                elapsed = time.monotonic() - started_at - paused_seconds
                # The shared deadline includes approval pauses for every child.
                if budget is None and elapsed > self.max_duration_seconds:
                    return self._failed(
                        emit,
                        run_events,
                        run_id,
                        task,
                        step - 1,
                        "达到运行时间上限",
                        continue_session=is_session_run,
                        messages=messages,
                    )
                if self.context_budget_chars is not None:
                    current_fingerprint = _messages_fingerprint(messages)
                    if current_fingerprint != self._last_compaction_fingerprint:
                        try:
                            compaction = self.compactor.compact(
                                messages,
                                self.context_budget_chars,
                                message_meta=message_ledger,
                                recall_available=self.recall_enabled,
                            )
                        except CompactionError as exc:
                            return self._failed(
                                emit,
                                run_events,
                                run_id,
                                task,
                                step - 1,
                                f"上下文压缩失败: {exc}",
                                parent_id=turn_parent_id,
                                continue_session=is_session_run,
                                messages=messages,
                            )
                        if compaction.before_characters > self.context_budget_chars:
                            compacted_meta = list(
                                getattr(compaction, "message_meta", ()) or ()
                            )
                            if len(compacted_meta) != len(compaction.messages):
                                compacted_meta = _ledger_for_messages(
                                    list(compaction.messages)
                                )
                            compacted_ids = [
                                meta.get("event_id") for meta in compacted_meta
                            ]
                            compacted_event = emit(
                                "context_compacted",
                                {
                                    "strategy": compaction.strategy,
                                    "budget_chars": self.context_budget_chars,
                                    "before_message_count": compaction.before_message_count,
                                    "after_message_count": compaction.after_message_count,
                                    "before_characters": compaction.before_characters,
                                    "after_characters": compaction.after_characters,
                                    "dropped_message_count": compaction.dropped_message_count,
                                    "messages": _trace_messages(compaction.messages, 0),
                                    "message_event_ids": compacted_ids,
                                    "manifest": getattr(compaction, "manifest", None),
                                    "recall_available": self.recall_enabled,
                                    **({"provider_context_omitted": True} if _has_provider_context(compaction.messages) else {}),
                                    "summary": compaction.summary,
                                },
                                parent_id=turn_parent_id,
                                provider_messages=compaction.messages,
                            )
                            messages = [dict(message) for message in compaction.messages]
                            for meta in compacted_meta:
                                if meta.get("type") == "summary" and not meta.get("event_id"):
                                    meta["event_id"] = compacted_event.event_id
                            message_ledger = [
                                dict(meta) for meta in compacted_meta
                            ]
                            turn_parent_id = compacted_event.event_id
                            self._last_compaction_fingerprint = _messages_fingerprint(messages)
                        else:
                            # The compactor may be called for an under-budget
                            # context; remember the snapshot so an unchanged
                            # context is not reconsidered on the next iteration.
                            self._last_compaction_fingerprint = current_fingerprint
                try:
                    response, request_event = request_model(
                        messages, tool_definitions, step=step, parent_id=turn_parent_id,
                    )
                except Exception as exc:  # model adapters expose errors as run failures
                    return self._failed(
                        emit,
                        run_events,
                        run_id,
                        task,
                        step,
                        f"模型调用失败: {exc}",
                        parent_id=last_model_event_id,
                        continue_session=is_session_run,
                        messages=messages,
                        termination_reason=exc.reason if isinstance(exc, BudgetExceeded) else "run_failed",
                    )
                _merge_usage(total_usage, response.usage)
                response_event = emit(
                    "model_responded",
                    {
                        "step": step,
                        "text": _clip(response.text, self.max_observation_chars),
                        "tool_calls": [
                            {"id": call.id, "name": call.name, "arguments": call.arguments}
                            for call in response.tool_calls
                        ],
                        "finish_reason": response.finish_reason,
                        **({"timing": response.timing} if response.timing else {}),
                        **({"provider_context_keys": sorted(response.provider_context)} if response.provider_context else {}),
                        **getattr(self.model, "trace_metadata", {}),
                    },
                    parent_id=request_event.event_id,
                    usage=response.usage,
                    provider_messages=[_assistant_message(response)],
                )
                append_message(
                    _assistant_message(response),
                    event_id=response_event.event_id,
                    step_value=step,
                    type_="model_responded",
                )
                if subtasks is not None:
                    subtasks.poll()
                check_execution_active()
                if not response.tool_calls and not (response.text or "").strip():
                    # Some models occasionally end a step with an empty reply
                    # and no tool call (finish_reason=stop, content="").  Treat
                    # that as a transient failure instead of "completing": ask
                    # the model to respond again up to the retry budget before
                    # falling back to the explicit empty-text marker.
                    empty_retries = 0
                    retried_ok = False
                    if self.empty_reply_retry_budget > 0:
                        for _retry in range(self.empty_reply_retry_budget):
                            empty_retries += 1
                            retry_message = {
                                "role": "user",
                                "content": (
                                    "你刚才返回了空回复。请重新回答：要么给出最终文本，"
                                    "要么调用工具继续工作，不要返回空内容。"
                                ),
                            }
                            retry_event = emit(
                                "empty_reply_retried",
                                {
                                    "step": step,
                                    "retry": empty_retries,
                                },
                                parent_id=response_event.event_id,
                            )
                            append_message(
                                retry_message,
                                event_id=retry_event.event_id,
                                step_value=step,
                                type_="empty_reply_retried",
                            )
                            try:
                                retried, retry_request = request_model(
                                    messages, visible_definitions(), step=step, parent_id=retry_event.event_id,
                                )
                            except Exception as exc:
                                return self._failed(
                                    emit,
                                    run_events,
                                    run_id,
                                    task,
                                    step,
                                    f"模型调用失败: {exc}",
                                    parent_id=last_model_event_id,
                                    continue_session=is_session_run,
                                    messages=messages,
                                    termination_reason=exc.reason if isinstance(exc, BudgetExceeded) else "run_failed",
                                )
                            _merge_usage(total_usage, retried.usage)
                            retried_event = emit(
                                "model_responded",
                                {
                                    "step": step,
                                    "text": _clip(
                                        retried.text, self.max_observation_chars
                                    ),
                                    "tool_calls": [
                                        {
                                            "id": call.id,
                                            "name": call.name,
                                            "arguments": call.arguments,
                                        }
                                        for call in retried.tool_calls
                                    ],
                                    "finish_reason": retried.finish_reason,
                                    **({"timing": retried.timing} if retried.timing else {}),
                                    **({"provider_context_keys": sorted(retried.provider_context)} if retried.provider_context else {}),
                                    **getattr(self.model, "trace_metadata", {}),
                                },
                                parent_id=retry_request.event_id,
                                usage=retried.usage,
                                provider_messages=[_assistant_message(retried)],
                            )
                            append_message(
                                _assistant_message(retried),
                                event_id=retried_event.event_id,
                                step_value=step,
                                type_="model_responded",
                            )
                            if retried.tool_calls or (retried.text or "").strip():
                                response = retried
                                response_event = retried_event
                                retried_ok = True
                                break
                            turn_parent_id = retried_event.event_id
                            response_event = retried_event
                            continue
                    if not retried_ok:
                        response = ModelResponse(
                            text="模型未返回文本。",
                            finish_reason=response.finish_reason,
                        )
                if subtasks is not None:
                    subtasks.poll()
                check_execution_active()
                if not response.tool_calls:
                    final_text = response.text or "模型未返回文本。"
                    patch_review = _run_patch_review(self.patch_reviewer)
                    completion_parent_id = response_event.event_id
                    if patch_review is not None:
                        review_event = emit(
                            "patch_reviewed",
                            patch_review.to_dict(),
                            parent_id=response_event.event_id,
                        )
                        completion_parent_id = review_event.event_id
                    completion = self.completion_contract.evaluate(
                        evidence_from_executions(
                            execution_evidence,
                            verifications=verification_evidence,
                            patch_review=patch_review,
                            repeated_failure_count=verification_repeat_count,
                        )
                    )
                    if subtasks is not None and (subtasks.pending_ids or subtasks.uncollected_ids):
                        missing_subtasks = "pending_subtasks" if subtasks.pending_ids else "uncollected_subtasks"
                        outstanding = (*subtasks.pending_ids, *subtasks.uncollected_ids)
                        completion = replace(
                            completion, accepted=False, reason="还有未交付的子任务",
                            missing=(*completion.missing, missing_subtasks),
                            feedback=(completion.feedback + "\n请用 manage_subtask 的 wait/get 收取结果，或 cancel 取消待执行任务："
                                      + ", ".join(outstanding)).strip(),
                            status="blocked" if completion.status == "blocked" else "rejected_continue",
                            termination_reason=(completion.termination_reason if completion.status == "blocked"
                                                else missing_subtasks),
                        )
                    if not completion.accepted:
                        completion_rejections += 1
                        if (
                            completion.status != "blocked"
                            and completion_rejections >= self.completion_rejection_budget
                        ):
                            completion = _blocked_decision(
                                completion,
                                reason="completion_rejection_budget_exhausted",
                                repeated_failure_count=verification_repeat_count,
                            )
                    completion_event = emit(
                        "completion_decided",
                        {
                            "step": step,
                            "contract": completion_contract_name,
                            "accepted": completion.accepted,
                            "status": completion.status,
                            "termination_reason": completion.termination_reason,
                            "reason": completion.reason,
                            "missing": list(completion.missing),
                            "feedback": completion.feedback,
                            "completion_rejections": completion_rejections,
                            "verification_attempts": completion.verification_attempts,
                            "repeated_failure_count": completion.repeated_failure_count,
                            "patch_review": (
                                completion.patch_review.to_dict()
                                if completion.patch_review is not None
                                else None
                            ),
                            "no_progress_steps": no_progress_steps,
                            "repeated_tool_failure_count": repeated_tool_failure_count,
                        },
                        parent_id=completion_parent_id,
                    )
                    if not completion.accepted:
                        if completion.status == "blocked":
                            blocked_messages = [
                                *messages,
                                {"role": "user", "content": completion.feedback},
                            ]
                            return self._failed(
                                emit,
                                run_events,
                                run_id,
                                task,
                                step,
                                completion.feedback or completion.reason,
                                parent_id=completion_event.event_id,
                                continue_session=is_session_run,
                                messages=blocked_messages,
                                completion_status="blocked",
                                termination_reason=completion.termination_reason,
                                completion_rejections=completion_rejections,
                                verification_attempts=completion.verification_attempts,
                                repeated_failure_count=verification_repeat_count,
                                no_progress_steps=no_progress_steps,
                                repeated_tool_failure_count=repeated_tool_failure_count,
                                patch_review=patch_review,
                            )
                        append_message(
                            {
                                "role": "user",
                                "content": completion.feedback,
                            },
                            event_id=completion_event.event_id,
                            step_value=step,
                            type_="completion_decided",
                        )
                        turn_parent_id = completion_event.event_id
                        continue
                    finished_event = emit(
                        "run_finished",
                        {
                            "success": True,
                            "steps": step,
                            "text": _clip(final_text, self.max_observation_chars),
                            "duration_seconds": round(time.monotonic() - started_at - paused_seconds, 3),
                            "completion_contract": completion_contract_name,
                            "completion_status": completion.status,
                            "termination_reason": completion.termination_reason,
                            "steps_used": step,
                            "completion_rejections": completion_rejections,
                            "verification_attempts": completion.verification_attempts,
                            "repeated_failure_count": verification_repeat_count,
                            "no_progress_steps": no_progress_steps,
                            "repeated_tool_failure_count": repeated_tool_failure_count,
                            "patch_review": (
                                completion.patch_review.to_dict()
                                if completion.patch_review is not None
                                else None
                            ),
                        },
                        parent_id=completion_event.event_id,
                        usage=total_usage,
                    )
                    if continue_session:
                        self._conversation = deepcopy(messages)
                        self._conversation_meta = deepcopy(message_ledger)
                        self._session_parent_id = finished_event.event_id
                    else:
                        self._conversation = []
                        self._conversation_meta = []
                    return RunResult(
                        run_id,
                        task,
                        final_text,
                        True,
                        step,
                        run_events,
                        session_id=self._session_id,
                        completion_status=completion.status,
                        termination_reason=completion.termination_reason,
                        steps_used=step,
                        completion_rejections=completion_rejections,
                        verification_attempts=completion.verification_attempts,
                        repeated_failure_count=verification_repeat_count,
                        no_progress_steps=no_progress_steps,
                        repeated_tool_failure_count=repeated_tool_failure_count,
                        patch_review=patch_review,
                        usage=dict(total_usage),
                        model_calls=finished_event.payload["model_calls"],
                    )

                for call in response.tool_calls:
                    if subtasks is not None:
                        subtasks.poll()
                    check_execution_active()
                    proposal = emit(
                        "tool_proposed",
                        {"step": step, "call_id": call.id, "tool": call.name, "arguments": call.arguments},
                        parent_id=response_event.event_id,
                    )
                    context = PolicyContext(
                        workspace=self.workspace,
                        interactive=is_interactive,
                        auto_approve=self.auto_approve,
                        step=step,
                        max_steps=self.max_steps,
                        mode=run_capability.mode.value,
                        side_effects_authorized=run_capability.side_effects_authorized,
                        memory_write_authorized=run_capability.memory_write_authorized,
                    )
                    decision = runtime_policy.decide(call.name, call.arguments, context)
                    policy_event = emit(
                        "policy_decided",
                        {
                            "call_id": call.id,
                            "tool": call.name,
                            "decision": decision.decision.value,
                            "reason": decision.reason,
                            "rule": decision.rule,
                        },
                        parent_id=proposal.event_id,
                    )
                    # Capability Gating v1 (spec 4.3 / 8): the first
                    # side-effect call under an un-escalated Run stops at the
                    # gate. The structured decision is recorded before the
                    # approval flow so the trace shows who was asked and why.
                    capability_gated = decision.rule == "capability_gate"
                    if capability_gated:
                        emit(
                            "capability_escalation_requested",
                            {
                                "tool": call.name,
                                "capability": WORKSPACE_MUTATION,
                                "decision": (
                                    "ask"
                                    if decision.decision is Decision.ASK
                                    else "deny"
                                ),
                                "source": "runtime_gate",
                            },
                            parent_id=policy_event.event_id,
                        )
                    if capability_gated and decision.decision is Decision.ASK:
                        decision, policy_event = resolve_approval(call, decision, policy_event)
                        if decision.decision is Decision.ALLOW:
                            # A capability grant does not authorize this call:
                            # check ordinary policy with the updated Run state.
                            run_capability.escalate(AUTHORIZATION_USER_APPROVAL)
                            escalated_event = emit(
                                "capability_escalated",
                                {
                                    "capability": WORKSPACE_MUTATION,
                                    "source": AUTHORIZATION_USER_APPROVAL,
                                    "run_scoped": True,
                                },
                                parent_id=policy_event.event_id,
                            )
                            context.side_effects_authorized = True
                            decision = runtime_policy.decide(call.name, call.arguments, context)
                            policy_event = emit(
                                "policy_decided",
                                {
                                    "call_id": call.id,
                                    "tool": call.name,
                                    "decision": decision.decision.value,
                                    "reason": decision.reason,
                                    "rule": decision.rule,
                                },
                                parent_id=escalated_event.event_id,
                            )
                            # Subsequent denials belong to ordinary policy;
                            # the capability grant remains valid for this Run.
                            capability_gated = False
                    if decision.decision is Decision.ASK:
                        decision, policy_event = resolve_approval(call, decision, policy_event)
                    if decision.decision is Decision.DENY:
                        # Capability Gating v1 (spec 6.4): the model must
                        # receive actionable feedback that says the side
                        # effect was NOT performed and what to do next; the
                        # structured trace keeps the original policy reason.
                        deny_output = decision.reason
                        if capability_gated:
                            deny_output = capability_deny_feedback(call.name)
                            emit(
                                "capability_escalation_denied",
                                {
                                    "tool": call.name,
                                    "capability": WORKSPACE_MUTATION,
                                    "reason": decision.reason,
                                    "interactive": is_interactive,
                                },
                                parent_id=policy_event.event_id,
                            )
                        elif (
                            run_capability.mode is TaskMode.ANSWER
                            and decision.rule == "tool_allowlist"
                        ):
                            deny_output = answer_tool_feedback(call.name)
                        result = ToolResult(
                            output=deny_output,
                            success=False,
                            error=decision.reason,
                            metadata={"policy": "deny", "rule": decision.rule},
                        )
                        finished_tool = emit(
                            "tool_finished",
                            _tool_payload(call, result, step, denied=True),
                            parent_id=policy_event.event_id,
                        )
                    else:
                        started_tool = emit(
                            "tool_started",
                            {"step": step, "call_id": call.id, "tool": call.name, "arguments": call.arguments},
                            parent_id=policy_event.event_id,
                        )
                        try:
                            executor = RuntimeToolExecutor(
                                subtasks.executor if subtasks is not None else self.executor,
                                navigator,
                                (lambda arguments: subtasks.delegate(
                                    arguments, parent_event_id=started_tool.event_id,
                                )) if subtasks is not None else None,
                                (lambda arguments: subtasks.manage(
                                    arguments, parent_event_id=started_tool.event_id,
                                )) if subtasks is not None else None,
                                (lambda arguments: self._run_recall(
                                    arguments,
                                    message_ledger=message_ledger,
                                    emit=emit,
                                    state=recall_state,
                                    cache=recall_cache,
                                    current_messages=messages,
                                )) if self.recall_enabled else None,
                                (lambda arguments: self._run_memory_read(
                                    arguments,
                                    emit=emit,
                                )) if self.memory_enabled else None,
                                (lambda arguments: self._run_remember(
                                    arguments,
                                    emit=emit,
                                )) if self.memory_write_enabled else None,
                            )
                            result = self.tools.invoke(call.name, executor, call.arguments)
                            result = _normalize_tool_result(result)
                        except Exception as exc:
                            result = ToolResult(output=f"工具异常: {exc}", success=False, error=str(exc))
                        finished_tool = emit(
                            "tool_finished",
                            _tool_payload(call, result, step),
                            parent_id=started_tool.event_id,
                        )
                        turn_parent_id = finished_tool.event_id
                        for changed in result.files_changed:
                            changed_event = emit(
                                "file_changed",
                                {"call_id": call.id, "tool": call.name, "path": changed},
                                parent_id=finished_tool.event_id,
                            )
                            if self.context_budget_chars is not None:
                                turn_parent_id = changed_event.event_id
                    if decision.decision is Decision.DENY:
                        turn_parent_id = finished_tool.event_id
                    if subtasks is not None:
                        subtasks.observe(call.name, call.arguments, result, parent_event_id=finished_tool.event_id)
                    execution_sequence = len(execution_evidence)
                    execution_evidence.append(
                        ToolExecutionEvidence(
                            tool=call.name,
                            arguments=dict(call.arguments),
                            success=result.success,
                            files_changed=tuple(result.files_changed),
                            output=result.output,
                            error=result.error,
                            step=step,
                            sequence=execution_sequence,
                        )
                    )
                    command_text = str(call.arguments.get("command", "")).strip()
                    if (
                        call.name == "run_command"
                        and verification_spec is not None
                        and command_text in verification_spec.commands
                    ):
                        observed = self.verification_executor.observe(
                            kind=verification_spec.kind,
                            command=command_text,
                            result=result,
                            step=step,
                            sequence=execution_sequence,
                        )
                        verification_evidence.append(observed)
                        if not observed.success:
                            fingerprint = observed.fingerprint()
                            if fingerprint == last_verification_failure_fingerprint:
                                verification_repeat_count += 1
                            else:
                                verification_repeat_count = 0
                            last_verification_failure_fingerprint = fingerprint
                        emit(
                            "verification_observed",
                            {
                                "kind": observed.kind,
                                "command": observed.command,
                                "success": observed.success,
                                "output": _clip(observed.output, self.max_observation_chars),
                                "error": observed.error,
                                "step": observed.step,
                                "attempt": len(verification_evidence),
                                "repeated_failure_count": verification_repeat_count,
                                "metadata": dict(observed.metadata),
                            },
                            parent_id=finished_tool.event_id,
                        )
                    observation_fingerprint = _tool_observation_fingerprint(
                        call,
                        result,
                    )
                    meaningful_progress = bool(result.success and result.files_changed)
                    if not meaningful_progress and observation_fingerprint != last_observation_fingerprint:
                        meaningful_progress = True
                    no_progress_steps = 0 if meaningful_progress else no_progress_steps + 1
                    last_observation_fingerprint = observation_fingerprint
                    if not result.success:
                        if observation_fingerprint == last_tool_failure_fingerprint:
                            repeated_tool_failure_count += 1
                        else:
                            repeated_tool_failure_count = 0
                        last_tool_failure_fingerprint = observation_fingerprint
                    else:
                        repeated_tool_failure_count = 0
                        last_tool_failure_fingerprint = None
                    progress_event = emit(
                        "progress_observed",
                        {
                            "step": step,
                            "tool": call.name,
                            "tool_signature": _tool_signature(call),
                            "result_fingerprint": hashlib.sha256(
                                observation_fingerprint.encode("utf-8")
                            ).hexdigest(),
                            "meaningful_progress": meaningful_progress,
                            "no_progress_steps": no_progress_steps,
                            "repeated_tool_failure_count": repeated_tool_failure_count,
                        },
                        parent_id=finished_tool.event_id,
                    )
                    tool_message = {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": _clip(result.as_message(), self.max_observation_chars),
                    }
                    append_message(
                        tool_message,
                        event_id=finished_tool.event_id,
                        step_value=step,
                        type_=("recall_tool" if call.name == "recall" else "tool_finished"),
                    )
                    stagnation_reason = _stagnation_reason(
                        no_progress_steps=no_progress_steps,
                        no_progress_budget=self.no_progress_step_budget,
                        repeated_tool_failure_count=repeated_tool_failure_count,
                        repeated_tool_failure_budget=self.repeated_tool_failure_budget,
                    )
                    if stagnation_reason is not None:
                        return self._failed(
                            emit,
                            run_events,
                            run_id,
                            task,
                            step,
                            "检测到连续无进展或重复工具失败，运行提前阻塞",
                            parent_id=progress_event.event_id,
                            continue_session=is_session_run,
                            messages=messages,
                            completion_status="blocked",
                            termination_reason="stagnated",
                            completion_rejections=completion_rejections,
                            verification_attempts=len(verification_evidence),
                            repeated_failure_count=verification_repeat_count,
                            no_progress_steps=no_progress_steps,
                            repeated_tool_failure_count=repeated_tool_failure_count,
                            patch_review=patch_review,
                        )

            # 步数耗尽：契约此前只在 `not response.tool_calls` 那一支被评估过，
            # 因此一直调用工具直到步数用完的运行从不评估契约。它和"什么都没做就
            # 耗尽"报出完全相同的 blocked / max_steps，调用方分不开两者。
            #
            # 这里补上评估，但**不改判**：契约接受的含义是"证据满足契约"，不是
            # "模型报告完成"。耗尽时模型没给出最终答复，`final_text` 是空的；把它
            # 转成成功等于替模型编造一个它没做出的完成声明。而且停不下来本身就是
            # 值得暴露的失败模式。所以 success / completion_status /
            # termination_reason 全部不动，只把裁决记进 trace。
            exhaustion_review = _run_patch_review(self.patch_reviewer)
            if exhaustion_review is not None:
                # 覆盖掉可能残留的旧值：`patch_review` 绑定在循环里某个更早的步骤，
                # 拿它当运行结束时的补丁状态就是报了一份过期快照。
                patch_review = exhaustion_review
                emit(
                    "patch_reviewed",
                    patch_review.to_dict(),
                    parent_id=turn_parent_id,
                )
            exhaustion_completion = self.completion_contract.evaluate(
                evidence_from_executions(
                    execution_evidence,
                    verifications=verification_evidence,
                    patch_review=patch_review,
                    repeated_failure_count=verification_repeat_count,
                )
            )
            # 独立事件类型，不复用 `completion_decided`：那个类型已经有三个消费者
            # 按语义计数——`benchmarks/run.py` 累加 rejections、
            # `_trace_completion_summary` 按后写覆盖读 termination_reason、
            # `SessionProjection` 把 rejecting 的裁决还原成一条用户反馈消息。
            # 在这里复用它会平移已发表的 rejections 计数、可能把 max_steps 覆盖成
            # 契约自己的 termination_reason，并往重放出来的对话里插入一条模型
            # 根本没机会响应的反馈。新类型对这三者都不可见。
            exhaustion_event = emit(
                "completion_evaluated_unfinished",
                {
                    "step": self.max_steps,
                    "contract": completion_contract_name,
                    "why": "max_steps",
                    "accepted": exhaustion_completion.accepted,
                    "status": exhaustion_completion.status,
                    "reason": exhaustion_completion.reason,
                    "missing": list(exhaustion_completion.missing),
                    "verification_attempts": exhaustion_completion.verification_attempts,
                    "repeated_failure_count": exhaustion_completion.repeated_failure_count,
                    "patch_review": (
                        exhaustion_completion.patch_review.to_dict()
                        if exhaustion_completion.patch_review is not None
                        else None
                    ),
                },
                parent_id=turn_parent_id,
            )
            if exhaustion_completion.accepted:
                exhaustion_error = (
                    f"达到最大步数 {self.max_steps}，模型仍未完成任务"
                    "（收集到的证据满足完成契约，但模型未给出最终答复）"
                )
            else:
                missing_text = "；".join(exhaustion_completion.missing)
                exhaustion_error = (
                    f"达到最大步数 {self.max_steps}，模型仍未完成任务"
                    f"（证据也不满足完成契约{'：' + missing_text if missing_text else ''}）"
                )
            return self._failed(
                emit,
                run_events,
                run_id,
                task,
                self.max_steps,
                exhaustion_error,
                parent_id=exhaustion_event.event_id,
                continue_session=is_session_run,
                messages=messages,
                completion_status="blocked",
                termination_reason="max_steps",
                completion_rejections=completion_rejections,
                verification_attempts=len(verification_evidence),
                repeated_failure_count=verification_repeat_count,
                no_progress_steps=no_progress_steps,
                repeated_tool_failure_count=repeated_tool_failure_count,
                patch_review=patch_review,
            )
        except KeyboardInterrupt:
            if budget is None:
                # Existing callers use an incomplete, flushed trace as a
                # recovery checkpoint and handle the interrupt themselves.
                raise
            budget.cancelled = True
            return self._failed(
                emit, run_events, run_id, task, step, "用户中断运行",
                parent_id=run_events[-1].event_id if run_events else None,
                continue_session=is_session_run, messages=messages,
                termination_reason="interrupted",
            )
        except Exception as exc:
            return self._failed(
                emit,
                run_events,
                run_id,
                task,
                step,
                f"运行时异常: {exc}",
                continue_session=is_session_run,
                messages=messages,
                termination_reason=exc.reason if isinstance(exc, BudgetExceeded) else "run_failed",
            )

    def _failed(
        self,
        emit: Callable[..., Event],
        run_events: list[Event],
        run_id: str,
        task: str,
        steps: int,
        error: str,
        *,
        parent_id: str | None = None,
        continue_session: bool = False,
        messages: Sequence[Mapping[str, Any]] = (),
        completion_status: str = "blocked",
        termination_reason: str = "run_failed",
        completion_rejections: int = 0,
        verification_attempts: int = 0,
        repeated_failure_count: int = 0,
        no_progress_steps: int = 0,
        repeated_tool_failure_count: int = 0,
        patch_review: PatchReviewEvidence | None = None,
    ) -> RunResult:
        failed_event = emit(
            "run_failed",
            {
                "success": False,
                "steps": steps,
                "steps_used": steps,
                "error": error,
                "completion_status": completion_status,
                "termination_reason": termination_reason,
                "completion_rejections": completion_rejections,
                "verification_attempts": verification_attempts,
                "repeated_failure_count": repeated_failure_count,
                "no_progress_steps": no_progress_steps,
                "repeated_tool_failure_count": repeated_tool_failure_count,
                "patch_review": patch_review.to_dict() if patch_review else None,
            },
            parent_id=parent_id,
        )
        if continue_session:
            self._conversation = deepcopy([dict(message) for message in messages])
            self._conversation_meta = _ledger_for_messages(messages)
            self._session_parent_id = failed_event.event_id
        else:
            self._conversation = []
            self._conversation_meta = []
        return RunResult(
            run_id,
            task,
            error,
            False,
            steps,
            run_events,
            error=error,
            session_id=self._session_id,
            completion_status=completion_status,
            termination_reason=termination_reason,
            steps_used=steps,
            completion_rejections=completion_rejections,
            verification_attempts=verification_attempts,
            repeated_failure_count=repeated_failure_count,
            no_progress_steps=no_progress_steps,
            repeated_tool_failure_count=repeated_tool_failure_count,
            patch_review=patch_review,
            usage=dict(failed_event.usage or {}),
            model_calls=int(failed_event.payload["model_calls"]),
        )


def _assistant_message(response: ModelResponse) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": response.text or ""}
    message.update({key: value for key, value in response.provider_context.items()
                    if key in PROVIDER_CONTEXT_FIELDS})
    if response.tool_calls:
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in response.tool_calls
        ]
    return message


def _tool_payload(call: ToolCall, result: ToolResult, step: int, *, denied: bool = False) -> dict[str, Any]:
    return {
        "step": step,
        "call_id": call.id,
        "tool": call.name,
        "success": result.success,
        "output": _clip(result.output, 12_000),
        "error": result.error,
        "files_changed": list(result.files_changed),
        "metadata": result.metadata,
        "denied": denied,
    }


def _normalize_tool_result(value: Any) -> ToolResult:
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, str):
        return ToolResult(output=value)
    if isinstance(value, Mapping):
        return ToolResult(
            output=str(value.get("output", value.get("content", ""))),
            success=bool(value.get("success", True)),
            files_changed=list(value.get("files_changed", [])),
            metadata=dict(value.get("metadata", {})),
            error=value.get("error"),
        )
    return ToolResult(output=str(value))


def _budget(
    value: Any,
    name: str,
    *,
    minimum: int,
    allow_none: bool = False,
) -> int | None:
    """Validate one loop-budget argument.

    ``bool`` is rejected explicitly: ``int(True)`` is 1, so a caller passing a
    flag by mistake would silently get a budget of 1 rather than an error.
    """

    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} 不能为 None")
    expected = "非负整数" if minimum == 0 else "正整数"
    if allow_none:
        expected += "或 None"
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是{expected}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是{expected}") from exc
    if parsed < minimum:
        raise ValueError(f"{name} 必须是{expected}")
    return parsed


def _recall_cache_key(store: SessionStore, events: Sequence[Event]) -> tuple[Any, ...]:
    path = getattr(store, "path", None)
    if path is not None:
        try:
            stat = Path(path).stat()
            return ("trace", str(path), stat.st_size, stat.st_mtime_ns)
        except OSError:
            return ("trace", str(path), len(events))
    return ("memory", id(store), len(events))


def _recall_hit_payload(hit: RecallHit) -> dict[str, Any]:
    return {
        "source_event_id": hit.source_event_id,
        "observed_in_event_id": hit.observed_in_event_id,
        "group": hit.group,
        "step": hit.step,
        "role": hit.role,
        "type": hit.type,
        "snippet": hit.snippet,
        "matched_terms": list(hit.matched_terms),
        "truncated": hit.truncated,
        "source_trace": hit.source_trace,
    }


def _recall_mode(value: Any) -> str:
    if isinstance(value, bool):
        raise ValueError("recall 必须是 off / auto / on")
    mode = str(value or "").strip().casefold()
    if mode not in {"off", "auto", "on"}:
        raise ValueError("recall 必须是 off / auto / on")
    return mode


def _memory_mode(value: Any) -> str:
    if isinstance(value, bool):
        raise ValueError("memory 必须是 off / read / write")
    mode = str(value or "").strip().casefold()
    if mode not in {"off", "read", "write"}:
        raise ValueError("memory 必须是 off / read / write")
    return mode


def _ledger_for_messages(
    messages: Sequence[Mapping[str, Any]],
    event_ids: Sequence[str | None] = (),
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        event_id = event_ids[index] if index < len(event_ids) else None
        result.append(
            {
                "role": message.get("role"),
                "event_id": event_id if isinstance(event_id, str) and event_id else None,
                "step": None,
                "type": None,
            }
        )
    return result


def _message_event_ids(
    ledger: Sequence[Mapping[str, Any]],
    count: int,
) -> list[str | None]:
    result: list[str | None] = []
    for index in range(count):
        meta = ledger[index] if index < len(ledger) else None
        event_id = meta.get("event_id") if isinstance(meta, Mapping) else None
        result.append(event_id if isinstance(event_id, str) and event_id else None)
    return result


def _step_from_entry(entry: Mapping[str, Any]) -> int | None:
    step_range = entry.get("step_range")
    if isinstance(step_range, list) and step_range and isinstance(step_range[0], int):
        return step_range[0]
    return None


def _clip_recall_text(value: Any, limit: int) -> tuple[str, bool]:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if limit <= 0 or len(text) <= limit:
        return text, False
    return text[: max(limit - 1, 0)] + "…", True


def _recall_event_content(event: Event) -> tuple[str, str]:
    payload = event.payload
    if event.type == "tool_finished":
        output = payload.get("output")
        text = output if isinstance(output, str) else str(output or "")
        if not payload.get("success"):
            error = payload.get("error")
            error_text = error if isinstance(error, str) else str(error or "")
            prefix = "工具执行失败"
            if error_text and error_text != text:
                prefix += f"（{error_text}）"
            if text and text != error_text:
                text = f"{prefix}:\n{text}"
            else:
                text = prefix
        return "tool", text
    if event.type == "model_responded":
        text = payload.get("text")
        text = text if isinstance(text, str) else str(text or "")
        calls = payload.get("tool_calls") or []
        if not text and isinstance(calls, list):
            names = [
                str(call.get("name"))
                for call in calls
                if isinstance(call, Mapping) and call.get("name")
            ]
            if names:
                text = "工具调用: " + ", ".join(names)
        return "assistant", text
    if event.type == "run_started":
        return "user", str(payload.get("task") or "")
    if event.type == "completion_decided":
        feedback = payload.get("feedback")
        if isinstance(feedback, str) and feedback:
            return "user", feedback
        missing = payload.get("missing") or []
        return "user", "完成契约未满足：" + ", ".join(str(item) for item in missing)
    if event.type == "empty_reply_retried":
        return "user", "你刚才返回了空回复。请重新回答：要么给出最终文本，要么调用工具继续工作，不要返回空内容。"
    if event.type == "context_compacted":
        return "system", str(payload.get("summary") or "")
    return "unknown", json.dumps(payload, ensure_ascii=False, default=str)


def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(limit - 24, 0)] + "…[已截断]"


def _has_provider_context(messages: Sequence[Mapping[str, Any]]) -> bool:
    return any(any(key in message for key in PROVIDER_CONTEXT_FIELDS) for message in messages)


def _trace_messages(messages: Sequence[Mapping[str, Any]], limit: int) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for message in messages:
        copied = {key: value for key, value in message.items() if key not in PROVIDER_CONTEXT_FIELDS}
        if "content" in copied:
            copied["content"] = _clip(copied["content"], limit)
        result.append(_json_safe(copied))
    return result


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        if isinstance(value, Mapping):
            return {str(key): _json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_safe(item) for item in value]
        return str(value)


def _messages_fingerprint(messages: Sequence[Mapping[str, Any]]) -> str:
    """Stable identity used to avoid compacting an unchanged context twice."""

    return json.dumps(
        [dict(message) for message in messages],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _merge_usage(total: dict[str, Any], current: Mapping[str, Any]) -> None:
    """Accumulate numeric usage counters; anything else takes the latest value.

    ``bool`` is excluded from the numeric case so a flag is replaced rather
    than summed into a meaningless count.
    """

    for key, value in current.items():
        previous = total.get(key)
        numeric = (
            isinstance(previous, (int, float))
            and not isinstance(previous, bool)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        )
        total[key] = previous + value if numeric else value


def _default_trace_path(workspace: Path) -> Path:
    return workspace / ".xi" / "traces" / f"{uuid4().hex}.jsonl"


def _context_map_selection(builder: ContextBuilder) -> dict[str, Any] | None:
    """Read the builder's audit record, when it keeps one.

    Only the ranked strategy exposes this; the record holds decision metadata
    (ranks, budget use, degradation) rather than the map text, which the Trace
    already stores inside ``model_requested.messages``.
    """

    selection = getattr(builder, "last_selection", None)
    to_dict = getattr(selection, "to_dict", None)
    if not callable(to_dict):
        return None
    payload = to_dict()
    return payload if isinstance(payload, dict) else None


def _adapter_name(adapter: Any, *, attribute: str = "name") -> str:
    """Trace-facing name for a swapped-in adapter.

    Falls back to the class name so a third-party adapter that declares no
    name still appears in the Trace as something identifiable.
    """

    declared = getattr(adapter, attribute, None)
    if isinstance(declared, str) and declared.strip():
        return declared.strip()
    return type(adapter).__name__


def _verification_spec(contract: CompletionContract) -> VerificationSpec | None:
    value = getattr(contract, "verification_spec", None)
    return value if isinstance(value, VerificationSpec) else None


def _completion_contract_metadata(contract: CompletionContract) -> dict[str, Any]:
    spec = _verification_spec(contract)
    result: dict[str, Any] = {
        "patch_review_required": bool(
            getattr(contract, "patch_review_required", False)
        )
    }
    if spec is not None:
        result["verification_spec"] = {
            "kind": spec.kind,
            "commands": list(spec.commands),
            "scope": list(spec.scope),
            "required": spec.required,
            "allow_unverified": spec.allow_unverified,
        }
    return result


def _model_budget_metadata(model: Model) -> dict[str, Any]:
    """Record the model's timing budget, when the adapter exposes one.

    Without this a Trace cannot explain why a run took three times the
    configured timeout: the retry count is invisible after the fact. Scripted
    and other adapters have no budget, so the keys are simply absent.
    """

    budget: dict[str, Any] = {}
    timeout = getattr(model, "timeout_seconds", None)
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        budget["model_timeout_seconds"] = float(timeout)
    retries = getattr(model, "max_retries", None)
    if isinstance(retries, int) and not isinstance(retries, bool):
        budget["model_max_retries"] = retries
    worst = getattr(model, "worst_case_seconds", None)
    if isinstance(worst, (int, float)) and not isinstance(worst, bool):
        budget["model_worst_case_seconds"] = round(float(worst), 1)
    return budget


def _verification_executor_metadata(executor: VerificationExecutor) -> dict[str, Any]:
    return {
        "adapter": str(getattr(executor, "name", type(executor).__name__)),
        "actual_executor": str(getattr(executor, "actual_executor", "unknown")),
        "requested_image": getattr(executor, "requested_image", None),
        "fallback": bool(getattr(executor, "fallback", False)),
    }


def _run_patch_review(reviewer: Any | None) -> PatchReviewEvidence | None:
    if reviewer is None:
        return None
    try:
        value = reviewer.review()
    except Exception as exc:
        return PatchReviewEvidence(
            passed=False,
            empty_patch=True,
            reason=f"补丁审查异常: {type(exc).__name__}: {exc}",
        )
    if isinstance(value, PatchReviewEvidence):
        return value
    if isinstance(value, Mapping):
        return PatchReviewEvidence(
            passed=bool(value.get("passed")),
            empty_patch=bool(value.get("empty_patch", False)),
            changed_files=tuple(str(item) for item in value.get("changed_files", ())),
            tracked_changed_files=tuple(
                str(item) for item in value.get("tracked_changed_files", ())
            ),
            untracked_files=tuple(str(item) for item in value.get("untracked_files", ())),
            removed_files=tuple(str(item) for item in value.get("removed_files", ())),
            suspicious_files=tuple(str(item) for item in value.get("suspicious_files", ())),
            excluded_files=tuple(str(item) for item in value.get("excluded_files", ())),
            reason=str(value.get("reason", "")),
        )
    return PatchReviewEvidence(
        passed=False,
        empty_patch=True,
        reason="补丁审查器返回了无法识别的结果",
    )


def _blocked_decision(
    decision: CompletionDecision,
    *,
    reason: str,
    repeated_failure_count: int,
) -> CompletionDecision:
    return CompletionDecision(
        False,
        decision.reason,
        missing=decision.missing,
        feedback=(
            decision.feedback
            + "\n完成拒绝预算已耗尽，运行被标记为 blocked；请改变策略或明确报告无法验证。"
        ),
        status="blocked",
        termination_reason=reason,
        verification_attempts=decision.verification_attempts,
        repeated_failure_count=repeated_failure_count,
        patch_review=decision.patch_review,
    )


def _tool_observation_fingerprint(call: ToolCall, result: ToolResult) -> str:
    output = str(result.output)
    if len(output) > 4_000:
        output = output[:4_000]
    return json.dumps(
        {
            "tool": call.name,
            "arguments": dict(call.arguments),
            "success": result.success,
            "output": output,
            "error": result.error,
            "files_changed": list(result.files_changed),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _tool_signature(call: ToolCall) -> str:
    return hashlib.sha256(
        json.dumps(
            {"tool": call.name, "arguments": dict(call.arguments)},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def _stagnation_reason(
    *,
    no_progress_steps: int,
    no_progress_budget: int | None,
    repeated_tool_failure_count: int,
    repeated_tool_failure_budget: int | None,
) -> str | None:
    if (
        repeated_tool_failure_budget is not None
        and repeated_tool_failure_count + 1 >= repeated_tool_failure_budget
    ):
        return "repeated_tool_failure"
    if no_progress_budget is not None and no_progress_steps >= no_progress_budget:
        return "no_progress"
    return None


__all__ = ["AgentRuntime", "RunResult"]
