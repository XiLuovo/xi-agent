from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from xi.context_artifacts import ContextArtifactError, ContextArtifactStore
from xi.executor import ExecutionLimits, RestrictedLocalExecutor


def test_executor_saves_body_before_preview_and_redacts(tmp_path, monkeypatch):
    store = ContextArtifactStore(tmp_path / "trace.jsonl", "session_a")
    executor = RestrictedLocalExecutor(tmp_path, limits=ExecutionLimits(max_output_chars=256))
    executor.context_artifact_sink = lambda text, upstream_truncated=False: store.save(
        text, source_event_id="event_a", tool="run_command", upstream_truncated=upstream_truncated)
    body = "x" * 40_000 + "needle_error API_KEY=supersecretvalue\n" + "y" * 10_000
    monkeypatch.setattr("xi.executor.run_with_tree_cleanup", lambda *args, **kwargs: (subprocess.CompletedProcess("test", 0, body, ""), False))
    result = executor.execute("run_command", {"command": "echo fixture"})
    assert result.success
    assert "needle_error" not in result.output
    reference = result.metadata["context_artifact"]
    assert reference["status"] == "complete"
    hits, incomplete = store.search("needle_error")
    assert not incomplete
    assert hits[0]["offset"] == 40_000
    page = json.loads(store.read({"artifact_id": reference["artifact_id"], "offset": hits[0]["offset"], "max_chars": 100}, {}).output)
    assert "needle_error" in page["text"]
    assert "supersecretvalue" not in page["text"]
    assert page["next_offset"] > page["offset"]

def test_unicode_long_line_paging_and_read_quota(tmp_path):
    store = ContextArtifactStore(tmp_path / "trace.jsonl", "session_a")
    reference = store.save("汉字" * 10_000, source_event_id="event_a", tool="read_file")
    state = {}
    first = json.loads(store.read({"artifact_id": reference["artifact_id"]}, state).output)
    second = json.loads(store.read({"artifact_id": reference["artifact_id"], "offset": first["next_offset"]}, state).output)
    assert first["text"] + second["text"] == ("汉字" * 10_000)[:second["end_offset"]]
    assert second["next_offset"] > first["next_offset"]
    assert state["chars"] <= 16_000
    store.read({"artifact_id": reference["artifact_id"]}, state)
    denied = store.read({"artifact_id": reference["artifact_id"]}, state)
    assert not denied.success
    assert "read_budget_exhausted" in denied.output

@pytest.mark.parametrize("arguments", [{"artifact_id": "../secret"}, {"artifact_id": "C:/secret"},
                                        {"artifact_id": "ctx_" + "a" * 32, "offset": -1},
                                        {"artifact_id": "ctx_" + "a" * 32, "max_chars": True}])
def test_reader_rejects_paths_and_invalid_offsets(tmp_path, arguments):
    store = ContextArtifactStore(tmp_path / "trace.jsonl", "session_a")
    try:
        result = store.read(arguments, {})
    except ValueError:
        return
    assert not result.success

def test_cross_session_and_corruption_are_unavailable(tmp_path):
    first = ContextArtifactStore(tmp_path / "trace.jsonl", "session_a")
    reference = first.save("body", source_event_id="event_a", tool="read_file")
    second = ContextArtifactStore(tmp_path / "trace.jsonl", "session_b")
    assert not second.read({"artifact_id": reference["artifact_id"]}, {}).success
    (first.root / (reference["artifact_id"] + ".txt")).write_text("broken", encoding="utf-8")
    assert not first.read({"artifact_id": reference["artifact_id"]}, {}).success
    with pytest.raises(ContextArtifactError):
        first.validate({reference["artifact_id"]})

def test_capacity_partial_and_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr("xi.context_artifacts.MAX_ARTIFACT_BYTES", 20)
    monkeypatch.setattr("xi.context_artifacts.MAX_SESSION_BYTES", 30)
    store = ContextArtifactStore(tmp_path / "trace.jsonl", "session_a")
    first = store.save("x" * 50, source_event_id="event_a", tool="read_file")
    assert first["status"] == "partial"
    assert first["storage_truncated"]
    assert first["missing_range"] == [20, 50]
    second = store.save("y" * 20, source_event_id="event_b", tool="read_file")
    assert second["status"] == "unavailable"
    assert second["reason"] == "session_capacity"
    assert store.read({"artifact_id": first["artifact_id"]}, {}).success

def test_save_failure_and_reparse_fail_closed(tmp_path, monkeypatch):
    store = ContextArtifactStore(tmp_path / "trace.jsonl", "session_a")
    monkeypatch.setattr(store, "_write", lambda *args: (_ for _ in ()).throw(OSError("unavailable")))
    assert store.save("body", source_event_id="event_a", tool="read_file")["status"] == "unavailable"
    other = ContextArtifactStore(tmp_path / "other.jsonl", "session_b")
    real_lstat = Path.lstat

    def flagged_lstat(path):
        if path == other.root.parent:
            return SimpleNamespace(st_mode=0, st_file_attributes=0x400)
        return real_lstat(path)

    monkeypatch.setattr(Path, "lstat", flagged_lstat)
    assert other.save("body", source_event_id="event_a", tool="read_file")["status"] == "unavailable"

@pytest.mark.parametrize("field,value", [
    ("status", []), ("source_event_id", None), ("tool", 42), ("chars", True),
    ("chars", 999), ("upstream_truncated", "false"), ("storage_truncated", None),
    ("saved_range", [1, 4]), ("missing_range", []), ("missing_range", "unknown"),
    ("status", "partial"), ("missing_range", [4, True]),
])
def test_malformed_manifest_fails_closed(tmp_path, field, value):
    store = ContextArtifactStore(tmp_path / "trace.jsonl", "session_a")
    reference = store.save("body", source_event_id="event_a", tool="read_file")
    manifest_path = store.root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["artifacts"][reference["artifact_id"]]
    if value is None:
        entry.pop(field)
    else:
        entry[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = store.read({"artifact_id": reference["artifact_id"]}, {})
    assert not result.success
    assert json.loads(result.output)["status"] == "unavailable"
    assert store.search("body") == ([], True)
    with pytest.raises(ContextArtifactError):
        store.validate({reference["artifact_id"]})
    assert store.save("another", source_event_id="event_b", tool="read_file")["status"] == "unavailable"
