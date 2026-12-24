"""Deterministic lexical recall over canonical Trace events (M1b).

Design boundaries:

* No embeddings and no cross-language rewrite.
* Search only *canonical* events (final user/assistant/tool text), never
  streaming deltas or repeated ``model_requested`` snapshots.
* Snippets are match-centred and capped; results are deduplicated by content
  hash and by source event id.
* This module is pure.  The runtime owns trace IO, the per-Run budget, the
  audit event, and the current-context exclusion set.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import unicodedata
from typing import Iterable, Mapping, Sequence

from .events import Event


MAX_QUERY_CHARS = 200
MAX_QUERY_TERMS = 64
MAX_SNIPPET_CHARS = 240
MAX_HITS = 5
MAX_TOTAL_CHARS = 1_200
MAX_ENTRIES = 200_000

_CANONICAL_TYPES = frozenset(
    {
        "run_started",
        "model_responded",
        "tool_finished",
        "completion_decided",
        "empty_reply_retried",
    }
)

_PATH_RE = re.compile(
    r"(?<![\w/.-])(?:[A-Za-z]:[\\/])?(?:[\w.-]+[\\/])+[\w.-]+"
)
_IDENTIFIER_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_WORD_RE = re.compile(r"\b[A-Za-z0-9]{2,}\b")
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password)"
    r"\s*[:=]\s*['\"]?([^\s'\",;]{6,})"
)
_KNOWN_KEY_RE = re.compile(r"\b(?:sk|xai|rk|pk)-[A-Za-z0-9_-]{8,}\b")


@dataclass(frozen=True, slots=True)
class RecallEntry:
    """One searchable, canonical piece of Trace text."""

    event_id: str
    event_type: str
    step: int | None
    role: str
    text: str
    content_hash: str
    group: int | None = None
    observed_in_event_id: str | None = None
    order: int = 0


@dataclass(frozen=True, slots=True)
class QueryTerms:
    paths: tuple[str, ...]
    identifiers: tuple[str, ...]
    words: tuple[str, ...]
    bigrams: tuple[str, ...]

    @property
    def all_terms(self) -> tuple[str, ...]:
        return (*self.paths, *self.identifiers, *self.words, *self.bigrams)


@dataclass(frozen=True, slots=True)
class _EntryTokens:
    paths: frozenset[str]
    identifiers: frozenset[str]
    words: frozenset[str]
    bigrams: frozenset[str]


@dataclass(frozen=True, slots=True)
class RecallHit:
    source_event_id: str
    observed_in_event_id: str | None
    group: int | None
    step: int | None
    role: str
    type: str
    snippet: str
    matched_terms: tuple[str, ...]
    truncated: bool
    score: int
    source_trace: str | None = None


@dataclass(frozen=True, slots=True)
class RecallSearch:
    hits: tuple[RecallHit, ...]
    total: int
    next_offset: int | None
    truncated: bool
    scan_truncated: bool
    terms: tuple[str, ...]


def canonical_entry(
    event: Event,
    *,
    group: int | None = None,
    observed_in_event_id: str | None = None,
    order: int = 0,
) -> RecallEntry | None:
    """Project one event into a canonical entry, or ``None`` if not searchable."""

    if event.type not in _CANONICAL_TYPES:
        return None
    text, role = _event_text(event)
    text = text.strip()
    if not text:
        return None
    step = event.payload.get("step")
    return RecallEntry(
        event_id=event.event_id,
        event_type=event.type,
        step=step if isinstance(step, int) and not isinstance(step, bool) else None,
        role=role,
        text=text,
        content_hash=content_hash(text),
        group=group,
        observed_in_event_id=observed_in_event_id,
        order=order,
    )


def canonical_entries(
    events: Sequence[Event],
    *,
    max_entries: int = MAX_ENTRIES,
) -> tuple[list[RecallEntry], bool]:
    """Project a Trace into searchable final text.

    Returns ``(entries, scan_truncated)``.  The second value is true when the
    caller's entry cap was reached; callers must surface that instead of
    pretending the missing tail does not exist.
    """

    group_map = _event_group_map(events)
    entries: list[RecallEntry] = []
    truncated = False
    for event in events:
        if event.type not in _CANONICAL_TYPES:
            continue
        if len(entries) >= max_entries:
            truncated = True
            break
        group, observed = group_map.get(event.event_id, (None, None))
        entry = canonical_entry(
            event,
            group=group,
            observed_in_event_id=observed,
            order=len(entries),
        )
        if entry is not None:
            entries.append(entry)
    return entries, truncated


def parse_query(query: str) -> QueryTerms:
    if not isinstance(query, str):
        raise ValueError("query 必须是文本")
    stripped = query.strip()
    if not stripped:
        raise ValueError("query 不能为空")
    if len(stripped) > MAX_QUERY_CHARS:
        raise ValueError(f"query 不能超过 {MAX_QUERY_CHARS} 字符")

    text = _normalize(redact_text(stripped))
    paths = list(dict.fromkeys(_PATH_RE.findall(text)))
    path_set = set(paths)
    path_parts = {
        part
        for value in paths
        for part in value.split("/")
        if part
    }
    path_blob = "/".join(paths)
    identifiers = [
        value
        for value in dict.fromkeys(_IDENTIFIER_RE.findall(text))
        if value not in path_set and value not in path_parts and value not in path_blob
    ]
    identifier_set = set(identifiers)
    words = [
        value
        for value in dict.fromkeys(_WORD_RE.findall(text))
        if value not in path_set
        and value not in path_parts
        and value not in identifier_set
        and value not in path_blob
    ]
    bigrams = list(dict.fromkeys(_cjk_bigrams(text)))

    remaining = MAX_QUERY_TERMS
    selected_paths = tuple(paths[:remaining])
    remaining -= len(selected_paths)
    selected_identifiers = tuple(identifiers[:remaining])
    remaining -= len(selected_identifiers)
    selected_words = tuple(words[:remaining])
    remaining -= len(selected_words)
    selected_bigrams = tuple(bigrams[:remaining])
    terms = QueryTerms(
        paths=selected_paths,
        identifiers=selected_identifiers,
        words=selected_words,
        bigrams=selected_bigrams,
    )
    if not terms.all_terms:
        raise ValueError("query 没有可检索的词")
    return terms


def search(
    entries: Sequence[RecallEntry],
    query: str,
    *,
    offset: int = 0,
    limit: int = MAX_HITS,
    max_chars: int = MAX_TOTAL_CHARS,
    exclude_event_ids: Iterable[str] = (),
    exclude_hashes: Iterable[str] = (),
    scan_truncated: bool = False,
) -> RecallSearch:
    """Rank entries, deduplicate, and return one page of match-centred hits."""

    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须是 >=0 的整数")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HITS:
        raise ValueError(f"limit 必须在 1–{MAX_HITS} 之间")
    if not isinstance(max_chars, int) or max_chars <= 0:
        raise ValueError("max_chars 必须是正整数")

    terms = parse_query(query)
    all_terms = terms.all_terms
    excluded = {value for value in exclude_event_ids if isinstance(value, str)}
    excluded_hashes = {value for value in exclude_hashes if isinstance(value, str)}
    scored: list[tuple[int, int, RecallEntry, tuple[str, ...]]] = []
    for entry in entries:
        if entry.event_id in excluded or entry.content_hash in excluded_hashes:
            continue
        normalized = _normalize(entry.text)
        if not any(term in normalized for term in all_terms):
            continue
        tokens = _entry_tokens(normalized)
        score, matched = _score(tokens, terms)
        if score > 0:
            scored.append((score, entry.order, entry, matched))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2].event_id))

    unique: list[tuple[int, RecallEntry, tuple[str, ...]]] = []
    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    for score, _order, entry, matched in scored:
        if entry.event_id in seen_ids or entry.content_hash in seen_hashes:
            continue
        seen_ids.add(entry.event_id)
        seen_hashes.add(entry.content_hash)
        unique.append((score, entry, matched))

    total = len(unique)
    page = unique[offset : offset + limit]
    hits: list[RecallHit] = []
    used_chars = 0
    truncated = False
    for score, entry, matched in page:
        snippet_limit = min(MAX_SNIPPET_CHARS, max(1, max_chars))
        snippet, clipped = make_snippet(entry.text, terms, max_chars=snippet_limit)
        snippet = redact_text(snippet)
        if used_chars + len(snippet) > max_chars:
            truncated = True
            break
        hits.append(
            RecallHit(
                source_event_id=entry.event_id,
                observed_in_event_id=entry.observed_in_event_id,
                group=entry.group,
                step=entry.step,
                role=entry.role,
                type=entry.event_type,
                snippet=snippet,
                matched_terms=tuple(redact_text(value) for value in matched),
                truncated=clipped,
                score=score,
            )
        )
        used_chars += len(snippet)
        truncated = truncated or clipped

    next_offset = offset + len(hits)
    if next_offset >= total:
        next_offset = None
    return RecallSearch(
        hits=tuple(hits),
        total=total,
        next_offset=next_offset,
        truncated=truncated,
        scan_truncated=scan_truncated,
        terms=all_terms,
    )


def make_snippet(text: str, terms: QueryTerms, *, max_chars: int = MAX_SNIPPET_CHARS) -> tuple[str, bool]:
    """Return a match-centred window and whether it was clipped."""

    if max_chars <= 0:
        return "", True
    normalized = _normalize(text)
    match_index: int | None = None
    matched_term: str | None = None
    for term in terms.all_terms:
        index = normalized.find(term)
        if index < 0:
            continue
        if match_index is None or index < match_index:
            match_index = index
            matched_term = term
    if match_index is None:
        return _clip_head(text, max_chars)

    line_start = text.rfind("\n", 0, match_index) + 1
    line_end = text.find("\n", match_index)
    if line_end < 0:
        line_end = len(text)

    start = line_start
    for _ in range(3):
        previous = text.rfind("\n", 0, max(start - 1, 0))
        if previous < 0:
            start = 0
            break
        start = previous + 1

    end = line_end
    for _ in range(5):
        following = text.find("\n", end + 1)
        if following < 0:
            end = len(text)
            break
        end = following

    snippet = text[start:end]
    prefix = start > 0
    suffix = end < len(text)
    clipped = prefix or suffix or len(snippet) > max_chars

    if len(snippet) > max_chars:
        original_len = len(snippet)
        local_match = max(0, min(match_index - start, original_len - 1))
        clip_start = max(0, local_match - max_chars // 2)
        clip_end = min(original_len, clip_start + max_chars)
        if clip_end - clip_start < max_chars:
            clip_start = max(0, clip_end - max_chars)
        snippet = snippet[clip_start:clip_end]
        prefix = prefix or clip_start > 0
        suffix = suffix or clip_end < original_len
        clipped = True

    if prefix:
        snippet = "…" + snippet
    if suffix:
        snippet = snippet + "…"
    if len(snippet) > max_chars:
        snippet = snippet[: max(max_chars - 1, 0)] + "…"
        clipped = True
    return snippet, clipped


def redact_text(value: str) -> str:
    """Redact the credential patterns that matter for a recall result."""

    redacted = _BEARER_RE.sub("Bearer <redacted>", value)
    redacted = _SECRET_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}=<redacted>",
        redacted,
    )
    return _KNOWN_KEY_RE.sub("<redacted>", redacted)


def _event_group_map(
    events: Sequence[Event],
) -> dict[str, tuple[int | None, str | None]]:
    result: dict[str, tuple[int | None, str | None]] = {}
    for event in events:
        if event.type != "context_compacted":
            continue
        manifest = event.payload.get("manifest")
        if not isinstance(manifest, Mapping):
            continue
        for group in manifest.get("dropped_groups", []) or []:
            if not isinstance(group, Mapping):
                continue
            group_number = group.get("group")
            if not isinstance(group_number, int) or isinstance(group_number, bool):
                group_number = None
            for event_id in group.get("event_ids", []) or []:
                if isinstance(event_id, str) and event_id:
                    result[event_id] = (group_number, event.event_id)
    return result


def _event_text(event: Event) -> tuple[str, str]:
    payload = event.payload
    if event.type == "run_started":
        return str(payload.get("task") or ""), "user"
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
        return text, "assistant"
    if event.type == "tool_finished":
        output = payload.get("output")
        text = output if isinstance(output, str) else str(output or "")
        if not payload.get("success"):
            error = payload.get("error")
            error_text = error if isinstance(error, str) else str(error or "")
            prefix = "工具执行失败"
            if error_text and error_text != text:
                prefix += f"（{error_text}）"
            text = f"{prefix}:\n{text}" if text and text != error_text else prefix
        return text, "tool"
    if event.type == "completion_decided":
        feedback = payload.get("feedback")
        if isinstance(feedback, str) and feedback:
            return feedback, "user"
        missing = payload.get("missing") or []
        return "完成契约未满足：" + ", ".join(str(item) for item in missing), "user"
    if event.type == "empty_reply_retried":
        return (
            "你刚才返回了空回复。请重新回答：要么给出最终文本，要么调用工具继续工作，不要返回空内容。",
            "user",
        )
    return "", "unknown"


def _entry_tokens(normalized: str) -> _EntryTokens:
    return _EntryTokens(
        paths=frozenset(_PATH_RE.findall(normalized)),
        identifiers=frozenset(_IDENTIFIER_RE.findall(normalized)),
        words=frozenset(_WORD_RE.findall(normalized)),
        bigrams=frozenset(_cjk_bigrams(normalized)),
    )


def _score(
    tokens: _EntryTokens,
    terms: QueryTerms,
) -> tuple[int, tuple[str, ...]]:
    score = 0
    matched: list[str] = []
    for term in terms.paths:
        if term in tokens.paths:
            score += 5
            matched.append(term)
    for term in terms.identifiers:
        if term in tokens.identifiers:
            score += 4
            matched.append(term)
    for term in terms.words:
        if term in tokens.words:
            score += 2
            matched.append(term)
    for term in terms.bigrams:
        if term in tokens.bigrams:
            score += 1
            matched.append(term)
    return score, tuple(matched)


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().replace("\\", "/")


def _cjk_bigrams(text: str) -> list[str]:
    result: list[str] = []
    for match in _CJK_RE.finditer(text):
        run = match.group(0)
        if len(run) == 1:
            result.append(run)
            continue
        result.extend(run[index : index + 2] for index in range(len(run) - 1))
    return result


def content_hash(text: str) -> str:
    return hashlib.sha256(_normalize(text).encode("utf-8")).hexdigest()


def _clip_head(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[: max(max_chars - 1, 0)] + "…", True


__all__ = [
    "MAX_ENTRIES",
    "MAX_HITS",
    "MAX_QUERY_CHARS",
    "MAX_QUERY_TERMS",
    "MAX_SNIPPET_CHARS",
    "MAX_TOTAL_CHARS",
    "QueryTerms",
    "RecallEntry",
    "RecallHit",
    "RecallSearch",
    "canonical_entries",
    "content_hash",
    "make_snippet",
    "parse_query",
    "redact_text",
    "search",
]
