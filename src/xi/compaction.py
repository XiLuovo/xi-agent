"""Deterministic, local conversation compaction for Xi.

The module deliberately exposes one small seam: a caller supplies a sequence
of chat messages and a character budget and receives a legal, self-contained
message sequence.  No model, filesystem, or external service is involved.

v1.1 adds an optional message ledger and a compaction manifest.  The manifest
is additive trace metadata: it records which groups were dropped, which source
event ids produced their messages, and a small entity index.  Exact expansion
(``recall(group=N)``) needs this manifest; the summary alone is only a table of
contents.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from typing import Any, Mapping, Protocol, Sequence


class CompactionError(ValueError):
    """Raised when a legal context cannot be represented within the budget."""


@dataclass(frozen=True, slots=True)
class CompactionResult:
    """A legal working-set snapshot and its auditable measurements."""

    messages: tuple[dict[str, Any], ...]
    before_message_count: int
    after_message_count: int
    before_characters: int
    after_characters: int
    dropped_message_count: int
    summary: str
    strategy: str = "deterministic-v1"
    # Additive v1.1 fields.  ``manifest`` is written into the
    # ``context_compacted`` trace event; ``message_meta`` stays aligned with
    # ``messages`` so the runtime can keep its Message Ledger in sync.
    manifest: dict[str, Any] | None = None
    message_meta: tuple[dict[str, Any], ...] = ()


class ContextCompactor(Protocol):
    """Small seam used by :class:`xi.runtime.AgentRuntime`."""

    def compact(
        self,
        messages: Sequence[Mapping[str, Any]],
        budget_chars: int,
        *,
        message_meta: Sequence[Mapping[str, Any]] | None = None,
        recall_available: bool = False,
    ) -> CompactionResult:
        ...


@dataclass(frozen=True, slots=True)
class _MessageGroup:
    index: int
    messages: tuple[dict[str, Any], ...]
    message_indices: tuple[int, ...] = ()
    meta: tuple[dict[str, Any], ...] = ()

    @property
    def roles(self) -> tuple[str, ...]:
        return tuple(str(message.get("role", "")) for message in self.messages)


class DeterministicCompactor:
    """Keep system intent and a recent legal tail, summarize older groups."""

    strategy = "deterministic-v1"

    def compact(
        self,
        messages: Sequence[Mapping[str, Any]],
        budget_chars: int,
        *,
        message_meta: Sequence[Mapping[str, Any]] | None = None,
        recall_available: bool = False,
    ) -> CompactionResult:
        budget = _validate_budget(budget_chars)
        normalized = _normalize_messages(messages)
        metas = _normalize_message_meta(normalized, message_meta)
        groups = _group_messages(normalized, metas)
        before_characters = message_characters(normalized)
        if before_characters <= budget:
            return CompactionResult(
                messages=tuple(deepcopy(normalized)),
                before_message_count=len(normalized),
                after_message_count=len(normalized),
                before_characters=before_characters,
                after_characters=before_characters,
                dropped_message_count=0,
                summary="未超过字符预算，无需压缩。",
                strategy=self.strategy,
                manifest=None,
                message_meta=tuple(deepcopy(metas)),
            )

        required = _required_group_indices(groups)
        if not required:
            raise CompactionError("上下文缺少初始 system 指令，无法安全压缩")

        # A recall result is the one tool group that must survive the next
        # compaction: dropping it immediately re-opens the hole recall just
        # filled.  Protect the newest such group and never evict it in the
        # optional-group walk below.
        protected = _protected_group_indices(groups)

        # Start with the required groups, then add the newest complete groups
        # until the deterministic summary and required context no longer fit.
        selected = set(required) | protected
        for group in reversed(groups):
            if group.index in selected:
                continue
            selected.add(group.index)
            candidate, _summary, _meta, _manifest = self._candidate(
                groups, selected, budget, recall_available=recall_available
            )
            if candidate is None:
                selected.remove(group.index)
                break

        # The previous pass may have stopped before an older optional group,
        # but removing an optional group can change the summary size.  Walk
        # backwards once more to keep the result stable and as recent as fits.
        while True:
            candidate, summary, ordered_meta, manifest = self._candidate(
                groups, selected, budget, recall_available=recall_available
            )
            if candidate is not None:
                break
            optional = [
                index
                for index in sorted(selected)
                if index not in required and index not in protected
            ]
            if not optional:
                raise CompactionError(
                    "字符预算过小，无法同时保留 system 指令、当前任务和压缩标记"
                )
            selected.remove(optional[0])

        assert candidate is not None
        assert summary is not None
        assert ordered_meta is not None
        after_characters = message_characters(candidate)
        if after_characters > budget:
            raise CompactionError(
                "字符预算过小，无法生成合法的压缩上下文"
            )
        dropped_messages = sum(
            len(group.messages) for group in groups if group.index not in selected
        )
        return CompactionResult(
            messages=tuple(deepcopy(candidate)),
            before_message_count=len(normalized),
            after_message_count=len(candidate),
            before_characters=before_characters,
            after_characters=after_characters,
            dropped_message_count=dropped_messages,
            summary=summary,
            strategy=self.strategy,
            manifest=deepcopy(manifest),
            message_meta=tuple(deepcopy(ordered_meta)),
        )

    def _candidate(
        self,
        groups: Sequence[_MessageGroup],
        selected: set[int],
        budget: int,
        *,
        recall_available: bool,
    ) -> tuple[
        list[dict[str, Any]] | None,
        str | None,
        list[dict[str, Any]] | None,
        dict[str, Any] | None,
    ]:
        dropped = [group for group in groups if group.index not in selected]
        entity_index = _collect_entities(dropped)
        summary = _history_summary(
            dropped,
            recall_available=recall_available,
            entity_index=entity_index,
        )
        manifest = _build_manifest(
            groups,
            selected,
            strategy=self.strategy,
            recall_available=recall_available,
            entity_index=entity_index,
        )
        summary_message = (
            {"role": "system", "content": summary} if dropped else None
        )
        ordered: list[dict[str, Any]] = []
        ordered_meta: list[dict[str, Any]] = []
        first_system = next(
            (group for group in groups if group.index in selected and "system" in group.roles),
            None,
        )
        if first_system is None:
            return None, None, None, None
        ordered.extend(deepcopy(list(first_system.messages)))
        ordered_meta.extend(deepcopy(list(first_system.meta)))
        if summary_message is not None:
            ordered.append(summary_message)
            ordered_meta.append(
                {"role": "system", "event_id": None, "step": None, "type": "summary"}
            )
        for group in groups:
            if group.index == first_system.index or group.index not in selected:
                continue
            ordered.extend(deepcopy(list(group.messages)))
            ordered_meta.extend(deepcopy(list(group.meta)))
        if message_characters(ordered) <= budget:
            return ordered, summary, ordered_meta, manifest

        # Preserve the required messages while shrinking only the explanatory
        # marker.  The marker remains explicit even at the smallest budget.
        if summary_message is not None:
            required_messages = [
                message
                for message in ordered
                if message is not summary_message
            ]
            required_characters = message_characters(required_messages)
            available = budget - required_characters
            minimum = "[Xi 历史压缩摘要：已省略历史消息。]"
            if available < _message_characters(summary_message):
                if available < len(
                    json.dumps(
                        {"role": "system", "content": minimum},
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                ):
                    return None, None, None, None
                summary = _clip_summary(summary, available)
                ordered = [
                    message
                    if message is not summary_message
                    else {"role": "system", "content": summary}
                    for message in ordered
                ]
            if message_characters(ordered) <= budget:
                return ordered, summary, ordered_meta, manifest
        return None, None, None, None


def message_characters(messages: Sequence[Mapping[str, Any]]) -> int:
    """Count normalized messages using stable JSON characters (not tokens)."""

    return sum(_message_characters(message) for message in messages)


def _message_characters(message: Mapping[str, Any]) -> int:
    return len(
        json.dumps(
            dict(message),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def _validate_budget(value: int) -> int:
    if isinstance(value, bool):
        raise CompactionError("context budget 必须是正整数")
    try:
        budget = int(value)
    except (TypeError, ValueError) as exc:
        raise CompactionError("context budget 必须是正整数") from exc
    if budget <= 0:
        raise CompactionError("context budget 必须是正整数")
    return budget


def _normalize_messages(value: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise CompactionError("模型上下文必须是消息序列")
    result: list[dict[str, Any]] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, Mapping):
            raise CompactionError(f"消息第 {index} 项不是对象")
        message = deepcopy(dict(item))
        role = message.get("role")
        if not isinstance(role, str) or not role.strip():
            raise CompactionError(f"消息第 {index} 项缺少有效 role")
        try:
            json.dumps(message, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise CompactionError(f"消息第 {index} 项不是合法 JSON 数据") from exc
        result.append(message)
    if not result:
        raise CompactionError("模型上下文为空，无法压缩")
    return result


def _normalize_message_meta(
    messages: Sequence[Mapping[str, Any]],
    message_meta: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Keep a small, JSON-safe ledger aligned with ``messages``.

    Callers that do not pass a ledger still get deterministic placeholders, so
    the manifest always has a stable shape.  Missing event ids stay ``None``;
    exact recall reports those messages as unavailable rather than inventing
    provenance.
    """

    if message_meta is None:
        return [
            {
                "role": str(message.get("role", "")),
                "event_id": None,
                "step": None,
                "type": None,
            }
            for message in messages
        ]
    if isinstance(message_meta, (str, bytes, bytearray)) or not isinstance(
        message_meta, Sequence
    ):
        raise CompactionError("message_meta 必须是消息序列")
    if len(message_meta) != len(messages):
        raise CompactionError("message_meta 长度必须与 messages 一致")
    result: list[dict[str, Any]] = []
    for index, (message, raw) in enumerate(zip(messages, message_meta), start=1):
        if not isinstance(raw, Mapping):
            raise CompactionError(f"message_meta 第 {index} 项不是对象")
        meta = dict(raw)
        event_id = meta.get("event_id")
        step = meta.get("step")
        event_type = meta.get("type")
        result.append(
            {
                "role": str(meta.get("role") or message.get("role", "")),
                "event_id": event_id if isinstance(event_id, str) and event_id else None,
                "step": step if isinstance(step, int) and not isinstance(step, bool) else None,
                "type": event_type if isinstance(event_type, str) and event_type else None,
            }
        )
    return result


def _group_messages(
    messages: Sequence[dict[str, Any]],
    metas: Sequence[Mapping[str, Any]],
) -> list[_MessageGroup]:
    groups: list[_MessageGroup] = []
    index = 0
    group_index = 0
    while index < len(messages):
        message = messages[index]
        role = message.get("role")
        if role == "tool":
            raise CompactionError("上下文包含没有对应 assistant tool_call 的 tool 消息")
        start = index
        group_messages = [message]
        group_meta = [dict(metas[index])]
        if role == "assistant" and _tool_call_ids(message):
            call_ids = _tool_call_ids(message)
            index += 1
            seen: set[str] = set()
            while index < len(messages) and messages[index].get("role") == "tool":
                tool_message = messages[index]
                call_id = tool_message.get("tool_call_id")
                if not isinstance(call_id, str) or call_id not in call_ids:
                    raise CompactionError("tool 消息未对应 assistant tool_call")
                if call_id in seen:
                    raise CompactionError(f"tool_call_id 重复: {call_id}")
                seen.add(call_id)
                group_messages.append(tool_message)
                group_meta.append(dict(metas[index]))
                index += 1
            if seen != set(call_ids):
                raise CompactionError("assistant tool_call 缺少完整的 tool 结果")
            groups.append(
                _MessageGroup(
                    group_index,
                    tuple(deepcopy(group_messages)),
                    tuple(range(start, index)),
                    tuple(deepcopy(group_meta)),
                )
            )
            group_index += 1
            continue
        groups.append(
            _MessageGroup(
                group_index,
                (deepcopy(message),),
                (start,),
                (deepcopy(group_meta[0]),),
            )
        )
        group_index += 1
        index += 1
    return groups


def _required_group_indices(groups: Sequence[_MessageGroup]) -> set[int]:
    system = next(
        (group for group in groups if group.messages[0].get("role") == "system"),
        None,
    )
    if system is None:
        return set()
    latest_user = next(
        (
            group
            for group in reversed(groups)
            if any(message.get("role") == "user" for message in group.messages)
        ),
        None,
    )
    required = {system.index}
    if latest_user is not None:
        required.add(latest_user.index)
    return required


def _protected_group_indices(groups: Sequence[_MessageGroup]) -> set[int]:
    candidates = [
        group.index
        for group in groups
        if any(meta.get("type") == "recall_tool" for meta in group.meta)
    ]
    return set(candidates[-1:])


def _tool_call_ids(message: Mapping[str, Any]) -> tuple[str, ...]:
    raw_calls = message.get("tool_calls")
    if not raw_calls:
        return ()
    if not isinstance(raw_calls, list):
        raise CompactionError("assistant.tool_calls 必须是列表")
    result: list[str] = []
    for call in raw_calls:
        if not isinstance(call, Mapping):
            raise CompactionError("assistant.tool_calls 包含无效项目")
        call_id = call.get("id") or call.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            raise CompactionError("assistant.tool_calls 缺少有效 id")
        if call_id in result:
            raise CompactionError(f"assistant tool_call id 重复: {call_id}")
        result.append(call_id)
    return tuple(result)


def _history_summary(
    groups: Sequence[_MessageGroup],
    *,
    recall_available: bool,
    entity_index: Mapping[str, Sequence[str]],
) -> str:
    if not groups:
        return ""
    parts = [
        f"第 {group.index + 1} 组({'/'.join(group.roles)})"
        for group in groups
    ]
    text = (
        "[Xi 历史压缩摘要：以下较旧消息已省略，不会重新执行工具。"
        f"共省略 {sum(len(group.messages) for group in groups)} 条消息；"
        + "；".join(parts)
        + "。"
    )
    entities = _render_entities(entity_index)
    if entities:
        text += f"可回查实体：{entities}。"
    if recall_available:
        text += "可用 recall(group=N) 精确展开，或用 recall(query=...) 搜索。"
    else:
        text += "本次未启用回查。"
    return text + "]"


def _build_manifest(
    groups: Sequence[_MessageGroup],
    selected: set[int],
    *,
    strategy: str,
    recall_available: bool,
    entity_index: Mapping[str, Sequence[str]],
) -> dict[str, Any]:
    dropped_groups: list[dict[str, Any]] = []
    for group in groups:
        if group.index in selected:
            continue
        dropped_groups.append(
            {
                "group": group.index + 1,
                "message_indices": list(group.message_indices),
                "roles": list(group.roles),
                "event_ids": [meta.get("event_id") for meta in group.meta],
                "step_range": _step_range(group.meta),
                "first_line": _first_line(group.messages),
                "entities": _extract_entities(
                    "\n".join(str(message.get("content") or "") for message in group.messages)
                ),
            }
        )
    return {
        "strategy": strategy,
        "message_index_base": 0,
        "recall_available": recall_available,
        "dropped_groups": dropped_groups,
        "kept_groups": [group.index + 1 for group in groups if group.index in selected],
        "entity_index": {
            key: list(values) for key, values in entity_index.items()
        },
    }


def _step_range(meta: Sequence[Mapping[str, Any]]) -> list[int] | None:
    steps = [
        item["step"]
        for item in meta
        if isinstance(item.get("step"), int) and not isinstance(item.get("step"), bool)
    ]
    if not steps:
        return None
    return [min(steps), max(steps)]


def _first_line(messages: Sequence[Mapping[str, Any]]) -> str:
    for message in messages:
        content = str(message.get("content") or "")
        for line in content.splitlines():
            stripped = line.strip()
            if stripped:
                return _clip_inline(stripped, 120)
    return ""


def _clip_inline(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(limit - 1, 0)] + "…"


_COMMON_WORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "have", "has",
        "not", "but", "are", "was", "were", "you", "your", "can", "will",
        "into", "then", "than", "when", "what", "where", "which", "how",
        "use", "using", "run", "file", "test", "tests", "code", "true",
        "false", "none", "null", "def", "class", "import", "return",
        "assistant", "tool", "system", "user", "recall", "group", "offset",
        "limit", "source_trace", "filler", "line", "done", "available",
        "message", "chars", "truncated", "next_offset", "manifest_available",
        "source_event_id", "observed_in_event_id", "model_responded",
        "read_file", "tool_finished", "appdata", "users", "tmp",
    }
)

_PATH_RE = re.compile(
    r"(?<![\w/.-])(?:[A-Za-z]:[\\/])?(?:[\w.-]+[\\/])+[\w.-]+"
)
_BACKTICK_RE = re.compile(r"`([^`\n]{2,120})`")
_IDENTIFIER_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_COMMAND_RE = re.compile(
    r"(?:^|[\s（(])((?:python(?:3)?|py|pytest|uv|poetry|npm|pnpm|yarn|cargo|go|make|tox|nox|git|pip)\b[^\n]*)",
    re.MULTILINE | re.IGNORECASE,
)
_ERROR_RE = re.compile(r"\b[A-Za-z_]*(?:Error|Exception)\b")
_HTTP_CODE_RE = re.compile(r"\b[1-5]\d{2}\b")


def _collect_entities(groups: Sequence[_MessageGroup]) -> dict[str, list[str]]:
    text = "\n".join(
        str(message.get("content") or "")
        for group in groups
        for message in group.messages
    )
    return _extract_entities(text)


def _extract_entities(text: str) -> dict[str, list[str]]:
    raw_paths = _unique(_PATH_RE.findall(text))
    noisy_segments: set[str] = set()
    for value in raw_paths:
        if _is_noisy_path(value) or not _is_plausible_path(value):
            noisy_segments.update(
                part for part in value.replace("\\", "/").split("/") if part
            )
    paths = [
        value
        for value in raw_paths
        if len(value) <= 200
        and "://" not in value
        and not _is_noisy_path(value)
        and _is_plausible_path(value)
    ]
    identifiers: list[str] = []
    for value in _unique(_BACKTICK_RE.findall(text)):
        if _IDENTIFIER_RE.fullmatch(value.strip()) and value.strip().casefold() not in _COMMON_WORDS:
            identifiers.append(value.strip())
    identifiers.extend(
        value
        for value in _unique(_IDENTIFIER_RE.findall(text))
        if value.casefold() not in _COMMON_WORDS
        and value not in noisy_segments
        and _looks_like_identifier(value)
    )
    commands = [
        _normalize_command(value)
        for value in _unique(_COMMAND_RE.findall(text))
    ]
    errors = _unique(_ERROR_RE.findall(text))
    errors.extend(_unique(_HTTP_CODE_RE.findall(text)))
    return {
        "paths": _cap(paths, 8),
        "identifiers": _cap(_unique(identifiers), 12),
        "commands": _cap([value for value in commands if value], 6),
        "errors": _cap(errors, 6),
    }


def _is_noisy_path(value: str) -> bool:
    folded = value.replace("\\", "/").casefold()
    if folded.startswith(("users/", "home/", "tmp/", "appdata/", "c:/users/")):
        return True
    return folded.startswith(".xi/") or "/.xi/" in folded


def _is_plausible_path(value: str) -> bool:
    normalized = value.replace("\\", "/")
    if "\n" in normalized or "\\n" in normalized:
        return False
    last = normalized.rsplit("/", 1)[-1]
    if "." in last:
        return True
    return normalized.startswith(("tests/", "src/", "docs/", "scripts/", "benchmarks/"))


def _looks_like_identifier(value: str) -> bool:
    if re.fullmatch(r"[0-9a-f]{16,}", value):
        return False
    if "_" in value or any(character.isdigit() for character in value):
        return True
    if value.isupper() and len(value) >= 2:
        return True
    return any(character.isupper() for character in value[1:])


def _normalize_command(value: str) -> str:
    cleaned = value.strip().rstrip("。；;，,）)")
    return _clip_inline(cleaned, 200)


def _unique(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


def _cap(values: Sequence[str], limit: int) -> list[str]:
    return list(values)[:limit]


def _render_entities(entity_index: Mapping[str, Sequence[str]]) -> str:
    values: list[str] = []
    for key in ("paths", "identifiers", "commands", "errors"):
        for value in entity_index.get(key, ()):
            if value:
                values.append(str(value))
    values = _unique(values)
    if not values:
        return ""
    rendered = "、".join(values)
    if len(rendered) <= 600:
        return rendered
    return rendered[:597] + "…"


def _clip_summary(value: str, available_characters: int) -> str:
    marker = "…]"
    # available_characters is a JSON-message budget, so find the largest
    # content that fits after accounting for the role/content wrapper.
    for length in range(len(value), -1, -1):
        candidate = value[:length]
        if length < len(value):
            candidate = candidate.rstrip(" ]") + marker
        message = {"role": "system", "content": candidate}
        if _message_characters(message) <= available_characters:
            return candidate
    return "[Xi 历史压缩摘要：已省略历史消息。]"


__all__ = [
    "CompactionError",
    "CompactionResult",
    "ContextCompactor",
    "DeterministicCompactor",
    "message_characters",
]
