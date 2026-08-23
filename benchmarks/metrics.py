"""Trace- and workspace-derived explanatory metrics for Xi benchmarks.

The public interface stays deliberately small: derive metrics for a fresh run,
or normalize them from an existing result.  Trace interpretation, path
normalization, legacy fallbacks, and patch measurement remain local here.
"""

from __future__ import annotations

from dataclasses import dataclass
import difflib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence


@dataclass(frozen=True, slots=True)
class BenchmarkMetrics:
    """Auditable localization and final-workspace metrics for one Case."""

    first_correct_file_step: int | None
    invalid_read_count: int
    patch_size_bytes: int
    files_changed_count: int
    correct_paths: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_correct_file_step": self.first_correct_file_step,
            "invalid_read_count": self.invalid_read_count,
            "patch_size_bytes": self.patch_size_bytes,
            "files_changed_count": self.files_changed_count,
            "correct_paths": list(self.correct_paths),
        }


def derive_benchmark_metrics(
    *,
    trace_path: Path,
    fixture_root: Path,
    workspace: Path,
    changed_paths: Sequence[str],
    correct_paths: Sequence[str],
) -> BenchmarkMetrics:
    """Derive metrics without interpreting free-form model prose."""

    normalized_correct = tuple(
        dict.fromkeys(
            path
            for value in correct_paths
            if (path := _normalize_relative_path(value))
        )
    )
    events = _read_events(trace_path)
    first_step, invalid_reads = _trace_metrics(events, normalized_correct)
    normalized_changes = tuple(
        dict.fromkeys(
            path
            for value in changed_paths
            if (path := _normalize_relative_path(value))
        )
    )
    return BenchmarkMetrics(
        first_correct_file_step=first_step,
        invalid_read_count=invalid_reads,
        patch_size_bytes=_patch_size_bytes(
            fixture_root.resolve(),
            workspace.resolve(),
            normalized_changes,
        ),
        files_changed_count=len(normalized_changes),
        correct_paths=normalized_correct,
    )


def read_result_metrics(result: Mapping[str, Any]) -> BenchmarkMetrics:
    """Normalize new and pre-v2 result shapes with conservative defaults."""

    nested = _mapping(result.get("localization_metrics"))
    trace = _mapping(result.get("trace"))
    changes = _mapping(result.get("workspace_changes"))
    first_step = _optional_nonnegative_int(
        _first_present(
            result.get("first_correct_file_step"),
            nested.get("first_correct_file_step"),
            trace.get("first_correct_file_step"),
        )
    )
    invalid_reads = _nonnegative_int(
        _first_present(
            result.get("invalid_read_count"),
            nested.get("invalid_read_count"),
            trace.get("invalid_read_count"),
        )
    )
    patch_size = _nonnegative_int(
        _first_present(
            result.get("patch_size_bytes"),
            nested.get("patch_size_bytes"),
            changes.get("patch_size_bytes"),
        )
    )
    changed_paths = changes.get("changed_paths")
    if not isinstance(changed_paths, list):
        changed_paths = result.get("files_changed")
    if not isinstance(changed_paths, list):
        changed_paths = _mapping(result.get("trace")).get("files_changed")
    fallback_changed_count = len(changed_paths) if isinstance(changed_paths, list) else 0
    changed_count_value = _first_present(
        result.get("files_changed_count"),
        nested.get("files_changed_count"),
        changes.get("files_changed_count"),
    )
    changed_count = (
        fallback_changed_count
        if changed_count_value is None
        else _nonnegative_int(changed_count_value)
    )
    raw_correct = nested.get("correct_paths")
    correct_paths = (
        tuple(
            path
            for value in raw_correct
            if (path := _normalize_relative_path(value))
        )
        if isinstance(raw_correct, list)
        else ()
    )
    return BenchmarkMetrics(
        first_correct_file_step=first_step,
        invalid_read_count=invalid_reads,
        patch_size_bytes=patch_size,
        files_changed_count=changed_count,
        correct_paths=correct_paths,
    )


def _read_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"trace 第 {line_number} 行不是合法 JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"trace 第 {line_number} 行必须是 JSON 对象")
        events.append(value)
    return events


def _trace_metrics(
    events: Sequence[Mapping[str, Any]],
    correct_paths: Sequence[str],
) -> tuple[int | None, int]:
    first_step: int | None = None
    invalid_reads = 0
    arguments_by_call: dict[str, Mapping[str, Any]] = {}

    for event in events:
        event_type = event.get("type")
        payload = _mapping(event.get("payload"))
        call_id = str(payload.get("call_id") or "")
        if event_type in {"tool_proposed", "tool_started"} and call_id:
            arguments_by_call[call_id] = _mapping(payload.get("arguments"))
            continue
        if event_type != "tool_finished":
            continue

        tool = str(payload.get("tool") or "")
        success = payload.get("success") is True
        if tool == "read_file" and not success:
            invalid_reads += 1
        if not success or first_step is not None or not correct_paths:
            continue

        step = _optional_nonnegative_int(payload.get("step"))
        if step is None:
            continue
        arguments = arguments_by_call.get(call_id, {})
        if tool == "read_file":
            metadata = _mapping(payload.get("metadata"))
            path = _normalize_relative_path(
                metadata.get("path") or arguments.get("path")
            )
            if path in correct_paths:
                first_step = step
        elif tool == "search_code":
            output = str(payload.get("output") or "")
            if _search_output_contains_path(output, correct_paths):
                first_step = step
        elif tool == "apply_patch":
            files_changed = payload.get("files_changed")
            if isinstance(files_changed, list) and any(
                _normalize_relative_path(value) in correct_paths
                for value in files_changed
            ):
                first_step = step

    return first_step, invalid_reads


def _search_output_contains_path(output: str, correct_paths: Sequence[str]) -> bool:
    for line in output.splitlines():
        normalized_line = line.replace("\\", "/").lstrip("./")
        if any(
            normalized_line == path or normalized_line.startswith(path + ":")
            for path in correct_paths
        ):
            return True
    return False


def _patch_size_bytes(
    fixture_root: Path,
    workspace: Path,
    changed_paths: Sequence[str],
) -> int:
    total = 0
    for relative in changed_paths:
        before = _read_under(fixture_root, relative)
        after = _read_under(workspace, relative)
        try:
            before_text = before.decode("utf-8")
            after_text = after.decode("utf-8")
        except UnicodeDecodeError:
            total += len(before) + len(after)
            continue
        diff = "".join(
            difflib.unified_diff(
                before_text.splitlines(keepends=True),
                after_text.splitlines(keepends=True),
                fromfile=f"a/{relative}",
                tofile=f"b/{relative}",
                n=0,
                lineterm="\n",
            )
        )
        total += len(diff.encode("utf-8"))
    return total


def _read_under(root: Path, relative: str) -> bytes:
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"指标路径超出工作区: {relative}") from exc
    return candidate.read_bytes() if candidate.is_file() else b""


def _normalize_relative_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _first_present(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _optional_nonnegative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _nonnegative_int(value: Any) -> int:
    parsed = _optional_nonnegative_int(value)
    return parsed if parsed is not None else 0


__all__ = [
    "BenchmarkMetrics",
    "derive_benchmark_metrics",
    "read_result_metrics",
]
